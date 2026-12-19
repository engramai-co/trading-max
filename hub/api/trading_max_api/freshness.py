"""Collect per-source runtime and snapshot freshness independent of manifest age."""

from __future__ import annotations

import json
import threading
import zlib
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from trading_max.analytics.etf_projection import ETF_SUMMARY_KEY, ETFPortfolio
from trading_max.application.account_selection import ACCOUNT_PROFILES, SELECTION_KEY
from trading_max.application.broker_stages import broker_snapshot_key
from trading_max.domain.freshness import (
    DataFreshnessReport,
    FreshnessAvailability,
    FreshnessReasonCode,
    MarketClockState,
    SessionCalendarProvider,
    SourceFreshness,
    SourceFreshnessSpec,
    SourceLineObservation,
    build_freshness_report,
    evaluate_source_freshness,
    in_local_window,
    max_local_slot_gap_seconds,
    next_local_slot,
    next_local_window_open,
    parse_utc_timestamp,
    publish_period_start_utc,
    publisher_local_date,
)
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError
from trading_max.reference import CatalogSecurityMaster, SecurityMasterCatalog, is_fund_instrument
from trading_max.reference.indices import INDEX_REGISTRY
from trading_max.research.calendars.catalog import CalendarSource, sources_for_instant
from trading_max.research.calendars.refresh import (
    MACRO_CACHE_INTERVAL_SECONDS,
    MACRO_EXPECTED_INTERVAL_SECONDS,
    MACRO_KEY,
    MACRO_STATUS_KEY,
)
from trading_max.research.coverage import row_clocks
from trading_max.research.fund_references import us_fund
from trading_max.research.held_funds import (
    BROKER_SNAPSHOT_KEY,
    LOOKTHROUGH_KEY,
    SECURITY_MASTER_KEY,
    FundListingIdentity,
    held_fund_positions,
    known_fund,
)
from trading_max.research.news import NEWS_KEY, NEWS_STATUS_KEY
from trading_max.research.venues import resolve_venue, watchlist_claims

from .alert_monitor import (
    ApiSessionCalendarProvider,
    classify_session_clock,
    resolve_session_calendar,
)
from .models import ArtifactInfo, SnapshotManifest
from .projections.broker import broker_observed_at, overlay_live_broker_snapshot
from .sector_monitor import OPEN_GRACE
from .sector_sessions import COMPLETE_AFTER, GIVE_UP_AFTER, MARKETS
from .typed_jobs import load_scheduled_research_universe, position_research_ticker
from .watchlist import TICKER_PATTERN

NEWS_CACHE_INTERVAL_SECONDS = 6 * 3600
_MAX_CACHE_ENTRIES = 64
_MAX_VERIFIED_ENTRIES = 256
_ARTIFACT_READ_ERRORS = (
    ArtifactIntegrityError,
    SnapshotIntegrityError,
    OSError,
    TypeError,
    ValueError,
    RecursionError,
    EOFError,
    zlib.error,
)
_VALID_AVAILABILITIES = frozenset(
    {
        "available",
        "not_yet_published",
        "missing",
        "missing_after_available",
        "error",
        "unknown",
    }
)
_ALERT_REASON_MAP: dict[str, FreshnessReasonCode] = {
    "empty_response": "empty_response",
    "stale_quote": "stale_quote",
    "wrong_session_quote": "wrong_session_quote",
    "regressed_quote": "regressed_quote",
    "invalid_quote": "invalid_quote",
    "venue_conflict": "venue_conflict",
    "unknown_exchange": "unknown_exchange",
    "artifact_unreadable": "artifact_unreadable",
    "fetch_error": "fetch_error",
    "rate_limited": "rate_limited",
}
_PROFILE_BY_CODE = dict(ACCOUNT_PROFILES)
_CODE_BY_PROFILE = {profile: code for code, profile in ACCOUNT_PROFILES}

_ARTIFACT_CACHE_LOCK = threading.Lock()
_ARTIFACT_CACHE: OrderedDict[tuple[str, str, str, str], tuple[tuple[Any, ...], dict[str, Any]]] = (
    OrderedDict()
)
_VERIFIED_ARTIFACTS: OrderedDict[tuple[str, str, str, str], tuple[Any, ...]] = OrderedDict()
_FAILED_JOB_STATUSES = frozenset({"failed", "interrupted"})
_ACTIVE_JOB_STATUSES = frozenset({"queued", "running"})


def _store_cache_id(store: Any) -> str:
    root = getattr(store, "data_root", None)
    cls = type(store)
    cls_tag = "" if cls.__name__ == "ArtifactStore" else f":{cls.__module__}.{cls.__qualname__}"
    if root is not None:
        return f"root:{root}{cls_tag}"
    return f"id:{id(store)}{cls_tag}"


def _artifact_physical_stamp(store: Any, ref: ArtifactInfo) -> tuple[Any, ...] | None:
    """Return a physical revision stamp (dev, ino, size, mtime_ns, ctime_ns, chunks/packs)."""

    try:
        stamp_fn = getattr(store, "artifact_stamp", None)
        if callable(stamp_fn):
            stamp = stamp_fn(ref)
            return stamp if isinstance(stamp, tuple) else None
        immutable = getattr(store, "immutable_artifacts", None)
        source_path = getattr(ref, "source_path", "") or ""
        if immutable is not None and source_path.startswith("artifacts/sha256/"):
            artifact_id = source_path.removeprefix("artifacts/sha256/")
            imm_stamp_fn = getattr(immutable, "stamp_for", None)
            if callable(imm_stamp_fn):
                stamp = imm_stamp_fn(artifact_id)
                return stamp if isinstance(stamp, tuple) else None
        root = getattr(store, "data_root", None)
        if isinstance(root, (Path, str)) and source_path:
            path = Path(root) / source_path
            if path.is_symlink() or path.parent.is_symlink():
                return None
            stat = path.stat()
            return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except (OSError, KeyError, RuntimeError, TypeError, ValueError):
        return None
    return None


def _artifact_cache_key(
    store: Any, manifest: SnapshotManifest, ref: ArtifactInfo
) -> tuple[str, str, str, str]:
    identity = manifest.run_id
    if ref.media_type == "application/json" and ref.source_path.startswith("artifacts/sha256/"):
        identity = ref.source_path
    return _store_cache_id(store), identity, ref.key, ref.sha256


def _evict_artifact_cache(cache_key: tuple[str, str, str, str]) -> None:
    _ARTIFACT_CACHE.pop(cache_key, None)
    _VERIFIED_ARTIFACTS.pop(cache_key, None)


def _read_cached_json(
    store: Any,
    manifest: SnapshotManifest,
    ref: ArtifactInfo | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Read an immutable JSON artifact with an LRU validated by content hash and file stamp.

    Returns ``(payload, unreadable)``.
    """

    if ref is None:
        return None, False
    cache_key = _artifact_cache_key(store, manifest, ref)
    stamp_before = _artifact_physical_stamp(store, ref) if ref.sha256 else None
    if ref.sha256:
        with _ARTIFACT_CACHE_LOCK:
            if stamp_before is not None:
                entry = _ARTIFACT_CACHE.get(cache_key)
                if entry is not None:
                    cached_stamp, cached_payload = entry
                    if cached_stamp == stamp_before:
                        _ARTIFACT_CACHE.move_to_end(cache_key)
                        return cached_payload, False
                    _evict_artifact_cache(cache_key)
            else:
                _evict_artifact_cache(cache_key)
    try:
        payload = store.read_json(manifest.run_id, ref.key)
    except FileNotFoundError:
        return None, False
    except _ARTIFACT_READ_ERRORS:
        return None, True
    if not isinstance(payload, dict):
        return None, True
    if ref.sha256 and stamp_before is not None:
        stamp_after = _artifact_physical_stamp(store, ref)
        if stamp_after == stamp_before:
            with _ARTIFACT_CACHE_LOCK:
                _ARTIFACT_CACHE[cache_key] = (stamp_after, payload)
                _ARTIFACT_CACHE.move_to_end(cache_key)
                while len(_ARTIFACT_CACHE) > _MAX_CACHE_ENTRIES:
                    _ARTIFACT_CACHE.popitem(last=False)
                _VERIFIED_ARTIFACTS[cache_key] = stamp_after
                _VERIFIED_ARTIFACTS.move_to_end(cache_key)
                while len(_VERIFIED_ARTIFACTS) > _MAX_VERIFIED_ENTRIES:
                    _VERIFIED_ARTIFACTS.popitem(last=False)
    return payload, False


def _verify_cached_json_readable(
    store: Any,
    manifest: SnapshotManifest,
    ref: ArtifactInfo | None,
) -> tuple[bool, bool]:
    """Verify an immutable JSON artifact passes integrity checks; validate cache against file stamp.

    Returns ``(present, unreadable)``. Does not retain decoded payloads in memory.
    """

    if ref is None:
        return False, False
    cache_key = _artifact_cache_key(store, manifest, ref)
    stamp_before = _artifact_physical_stamp(store, ref) if ref.sha256 else None
    if ref.sha256:
        with _ARTIFACT_CACHE_LOCK:
            if stamp_before is not None:
                entry = _ARTIFACT_CACHE.get(cache_key)
                if entry is not None:
                    if entry[0] == stamp_before:
                        _ARTIFACT_CACHE.move_to_end(cache_key)
                        return True, False
                    _evict_artifact_cache(cache_key)
                verified_stamp = _VERIFIED_ARTIFACTS.get(cache_key)
                if verified_stamp is not None:
                    if verified_stamp == stamp_before:
                        _VERIFIED_ARTIFACTS.move_to_end(cache_key)
                        return True, False
                    _evict_artifact_cache(cache_key)
            else:
                _evict_artifact_cache(cache_key)
    try:
        payload = store.read_json(manifest.run_id, ref.key)
    except FileNotFoundError:
        return False, False
    except _ARTIFACT_READ_ERRORS:
        return True, True
    if not isinstance(payload, dict):
        return True, True
    if ref.sha256 and stamp_before is not None:
        stamp_after = _artifact_physical_stamp(store, ref)
        if stamp_after == stamp_before:
            with _ARTIFACT_CACHE_LOCK:
                _VERIFIED_ARTIFACTS[cache_key] = stamp_after
                _VERIFIED_ARTIFACTS.move_to_end(cache_key)
                while len(_VERIFIED_ARTIFACTS) > _MAX_VERIFIED_ENTRIES:
                    _VERIFIED_ARTIFACTS.popitem(last=False)
    return True, False


def _parse_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _valid_enrollment(ts: datetime | None, now: datetime) -> datetime | None:
    if ts is None:
        return None
    utc = ts.astimezone(UTC)
    if utc > now:
        return None
    return utc


def _parse_hhmm(value: str) -> time:
    hour_text, minute_text = value.split(":", 1)
    return time(hour=int(hour_text), minute=int(minute_text))


def _interval_slot_start(
    instant: datetime,
    interval_seconds: int,
    *,
    timezone: str,
    window_start: str,
) -> datetime:
    zone = ZoneInfo(timezone)
    local = instant.astimezone(zone)
    start = datetime.combine(local.date(), _parse_hhmm(window_start), tzinfo=zone)
    step_seconds = max(1, interval_seconds)
    elapsed = max(0, int((local - start).total_seconds()))
    bucket = elapsed - elapsed % step_seconds
    return (start + timedelta(seconds=bucket)).astimezone(UTC)


def _first_due_local(
    enrolled_at: datetime | None,
    timezone: str,
    local_times: Sequence[str],
    now: datetime,
    *,
    scheduler: Any = None,
) -> datetime | None:
    anchor = _valid_enrollment(enrolled_at, now)
    if anchor is None:
        return None
    if scheduler is not None:
        sched_fn = getattr(scheduler, "first_due_at", None)
        if callable(sched_fn):
            try:
                computed = sched_fn(anchor)
                if isinstance(computed, datetime):
                    return computed.astimezone(UTC)
            except (TypeError, ValueError):
                pass
    return next_local_slot(anchor, timezone, local_times)


def _first_due_interval(
    enrolled_at: datetime | None,
    interval_seconds: int,
    *,
    timezone: str | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
    weekdays: Sequence[int] = (1, 2, 3, 4, 5, 6, 7),
    now: datetime,
    scheduler: Any = None,
) -> datetime | None:
    anchor = _valid_enrollment(enrolled_at, now)
    if anchor is None:
        return None
    if scheduler is not None:
        sched_fn = getattr(scheduler, "first_due_at", None)
        if callable(sched_fn):
            try:
                computed = sched_fn(anchor)
                if isinstance(computed, datetime):
                    return computed.astimezone(UTC)
            except (TypeError, ValueError):
                pass
    step_seconds = max(1, interval_seconds)
    step = timedelta(seconds=step_seconds)
    if window_start is not None and window_end is not None and timezone is not None:
        if not in_local_window(anchor, timezone, window_start, window_end, weekdays):
            return next_local_window_open(anchor, timezone, window_start, weekdays)
        return (
            _interval_slot_start(
                anchor,
                step_seconds,
                timezone=timezone,
                window_start=window_start,
            )
            + step
        )
    return anchor + step


def _job_status_text(job: Any) -> str:
    raw = getattr(job, "status", None)
    if raw is None:
        return ""
    value = getattr(raw, "value", raw)
    return str(value).strip().lower()


def _read_scheduler_latest_attempt(
    scheduler: Any,
    *,
    reconciliation_only: bool = False,
) -> Any | None:
    if scheduler is None:
        return None
    latest_fn = getattr(scheduler, "latest_attempt", None)
    if callable(latest_fn):
        try:
            if reconciliation_only:
                return latest_fn(reconciliation_only=True)
            return latest_fn()
        except TypeError:
            try:
                return latest_fn()
            except Exception:
                return None
        except Exception:
            return None
    return getattr(scheduler, "last_job", None)


def _publication_grace(
    scheduler: Any, now: datetime, *, live: bool = False, reconciliation_only: bool = False
) -> int:
    job = _read_scheduler_latest_attempt(scheduler, reconciliation_only=reconciliation_only)
    if _job_status_text(job) not in _ACTIVE_JOB_STATUSES:
        return 0
    slot = parse_utc_timestamp(getattr(job, "scheduled_for", None))
    limit = 90 if live else 900
    return limit if slot is not None and slot <= now <= slot + timedelta(seconds=limit) else 0


def _scheduler_attempt_outcome(
    scheduler: Any,
    *,
    enrolled_at: datetime | None,
    now: datetime,
    interval_seconds: int | None = None,
    timezone: str | None = None,
    window_start: str | None = None,
    after_artifact_at: datetime | None = None,
    no_snapshot: bool = False,
    reconciliation_only: bool = False,
    ticker: str | None = None,
    profile: str | None = None,
    stage_name: str | None = None,
) -> tuple[datetime | None, FreshnessReasonCode | None, datetime | None]:
    """Inspect a scheduler's latest job without mutating scheduler state.

    Returns ``(failed_attempt_at, error_reason, active_slot_deadline)``.
    """

    job = _read_scheduler_latest_attempt(scheduler, reconciliation_only=reconciliation_only)
    if job is None:
        return None, None, None
    status = _job_status_text(job)
    if not status:
        return None, None, None
    ticker_explicitly_listed = False
    if ticker is not None:
        raw_tickers = getattr(job, "tickers", None)
        if isinstance(raw_tickers, (list, tuple, set, frozenset)) and raw_tickers:
            normalized = {str(item).strip().upper() for item in raw_tickers if str(item).strip()}
            if ticker.upper() not in normalized:
                return None, None, None
            ticker_explicitly_listed = True
    profile_explicitly_listed = False
    if profile is not None:
        profile_key = profile.strip().lower()
        code_key = _CODE_BY_PROFILE.get(profile_key, "").lower()
        raw_profiles = getattr(job, "profiles", None) or getattr(job, "accounts", None)
        if isinstance(raw_profiles, (list, tuple, set, frozenset)) and raw_profiles:
            normalized_profiles = {
                str(item).strip().lower() for item in raw_profiles if str(item).strip()
            }
            if profile_key not in normalized_profiles and (
                not code_key or code_key not in normalized_profiles
            ):
                return None, None, None
            profile_explicitly_listed = True

    stage_started_at: datetime | None = None
    if stage_name is not None:
        raw_stages = getattr(job, "stages", None)
        if isinstance(raw_stages, (list, tuple)):
            for stage in raw_stages:
                if getattr(stage, "name", None) == stage_name:
                    stage_started_at = parse_utc_timestamp(getattr(stage, "started_at", None))
                    break

    finished_at = parse_utc_timestamp(getattr(job, "finished_at", None))
    started_at = parse_utc_timestamp(getattr(job, "started_at", None))
    created_at = parse_utc_timestamp(getattr(job, "created_at", None))
    scheduled_for = parse_utc_timestamp(getattr(job, "scheduled_for", None))
    attempt_at = finished_at or started_at or created_at
    if attempt_at is not None and attempt_at > now:
        return None, None, None
    if after_artifact_at is not None and attempt_at is not None and attempt_at <= after_artifact_at:
        return None, None, None

    is_terminal = status in _FAILED_JOB_STATUSES or status == "succeeded"
    is_active = status in _ACTIVE_JOB_STATUSES
    anchor = _valid_enrollment(enrolled_at, now)
    if anchor is not None:
        if finished_at is not None and finished_at < anchor:
            return None, None, None
        if is_terminal:
            if attempt_at is not None and attempt_at < anchor:
                return None, None, None
            effective_start = stage_started_at or started_at or created_at
            if (
                profile is not None
                and not profile_explicitly_listed
                and effective_start is not None
                and effective_start < anchor
            ):
                return None, None, None
            if (
                ticker is not None
                and not ticker_explicitly_listed
                and effective_start is not None
                and effective_start < anchor
            ):
                return None, None, None
            if attempt_at is None and (scheduled_for is None or scheduled_for < anchor):
                return None, None, None
        elif is_active:
            relevant = (attempt_at is not None and attempt_at >= anchor) or (
                scheduled_for is not None and scheduled_for >= anchor
            )
            if (
                not relevant
                and scheduled_for is not None
                and interval_seconds is not None
                and timezone is not None
                and window_start is not None
            ):
                slot_fn = getattr(scheduler, "slot_for", None)
                anchor_slot = (
                    slot_fn(anchor)
                    if callable(slot_fn)
                    else _interval_slot_start(
                        anchor,
                        interval_seconds,
                        timezone=timezone,
                        window_start=window_start,
                    )
                )
                if isinstance(anchor_slot, datetime) and scheduled_for >= anchor_slot.astimezone(
                    UTC
                ):
                    relevant = True
            if not relevant:
                return None, None, None
        else:
            return None, None, None

    if status in _FAILED_JOB_STATUSES:
        return attempt_at or scheduled_for or now, "fetch_error", None
    if no_snapshot and status == "succeeded":
        return attempt_at or scheduled_for or now, "snapshot_missing", None
    if is_active and scheduled_for is not None and interval_seconds:
        return None, None, scheduled_for + timedelta(seconds=max(1, interval_seconds))
    return None, None, None


def _first_due_session(
    enrolled_at: datetime | None,
    interval_seconds: int,
    clock: MarketClockState | None,
    now: datetime,
    *,
    open_grace_seconds: int = 0,
) -> datetime | None:
    anchor = _valid_enrollment(enrolled_at, now)
    if anchor is None or clock is None or not clock.is_open or clock.current_session is None:
        return None
    session_ready = clock.current_session.open_at.astimezone(UTC) + timedelta(
        seconds=max(0, open_grace_seconds)
    )
    return max(anchor, session_ready) + timedelta(seconds=max(1, interval_seconds))


def _clock_for(
    calendar: str | None,
    now: datetime,
    provider: SessionCalendarProvider,
    cache: dict[str, MarketClockState | None],
) -> MarketClockState | None:
    return classify_session_clock(calendar, now, provider, cache)


def _resolve_profiles(
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    broker_profiles: Iterable[str] | None,
) -> tuple[str, ...]:
    if broker_profiles is not None:
        return tuple(sorted({str(p) for p in broker_profiles if str(p) in _CODE_BY_PROFILE}))
    if latest is not None:
        selection, _ = _read_cached_json(store, latest, refs.get(SELECTION_KEY))
        if isinstance(selection, dict) and isinstance(selection.get("profiles"), list):
            return tuple(
                sorted({str(p) for p in selection["profiles"] if str(p) in _CODE_BY_PROFILE})
            )
        canonical, _ = _read_cached_json(
            store, latest, refs.get("account/broker_snapshot_metrics.json")
        )
        accounts = canonical.get("accounts") if isinstance(canonical, dict) else None
        if isinstance(accounts, dict):
            selected = tuple(
                sorted(_PROFILE_BY_CODE[code] for code in accounts if code in _PROFILE_BY_CODE)
            )
            if selected:
                return selected
    return ("invest", "isa")


def _newest_timestamp(*values: datetime | None) -> datetime | None:
    present = [item.astimezone(UTC) for item in values if item is not None]
    return max(present) if present else None


def _account_observed(payload: dict[str, Any] | None, code: str) -> datetime | None:
    if not isinstance(payload, dict):
        return None
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return None
    account = accounts.get(code)
    if not isinstance(account, dict):
        return None
    return broker_observed_at(account)


def _raw_broker_observed(
    store: Any,
    latest: SnapshotManifest,
    refs: dict[str, ArtifactInfo],
    profile: str,
    *,
    intraday: bool,
) -> tuple[datetime | None, bool, datetime | None]:
    ref = refs.get(broker_snapshot_key(profile, intraday=intraday))
    if ref is None:
        return None, False, None
    ref_generated = parse_utc_timestamp(ref.generated_at)
    payload, unreadable = _read_cached_json(store, latest, ref)
    if unreadable:
        return None, True, ref_generated
    if not isinstance(payload, dict):
        return None, False, ref_generated
    observed = broker_observed_at(payload)
    if observed is None and isinstance(payload.get("fetched_at"), str):
        observed = parse_utc_timestamp(payload.get("fetched_at"))
    return observed or ref_generated, False, ref_generated


def _watchlist_snapshot(watchlist: Any) -> tuple[list[Any], bool]:
    """Read current watchlist items without creating, migrating, or writing workspace files."""

    if watchlist is None:
        return [], False
    peek = getattr(watchlist, "peek_items", None)
    if callable(peek):
        try:
            return list(peek()), True
        except (OSError, TypeError, ValueError):
            return [], False
    path = getattr(watchlist, "path", None)
    if path is not None:
        try:
            if not path.is_file():
                return [], True
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return [], False
        raw_items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(raw_items, list):
            return [], False
        return [
            SimpleNamespace(
                ticker=str(entry.get("ticker") or ""),
                exchange=str(entry.get("exchange") or ""),
                exchange_source=entry.get("exchangeSource") or entry.get("exchange_source"),
                bloomberg_ticker=str(
                    entry.get("bloombergTicker") or entry.get("bloomberg_ticker") or ""
                ),
                added_at=parse_utc_timestamp(entry.get("addedAt") or entry.get("added_at")),
            )
            for entry in raw_items
            if isinstance(entry, dict) and entry.get("ticker")
        ], True
    return [], False


def _watchlist_metadata(
    watchlist_items: Sequence[Any],
) -> tuple[list[str], dict[str, datetime | None]]:
    added_at: dict[str, datetime | None] = {}
    for item in watchlist_items:
        ticker = str(getattr(item, "ticker", "") or "").strip().upper()
        if not ticker:
            continue
        ts = parse_utc_timestamp(getattr(item, "added_at", None))
        if ticker not in added_at or (
            ts is not None and (added_at[ticker] is None or ts > added_at[ticker])
        ):
            added_at[ticker] = ts
    return sorted(added_at), added_at


def _row_is_fund(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    asset_type = row.get("asset_type") or row.get("assetType")
    return asset_type == "MUTUALFUND" or is_fund_instrument(quote_type=asset_type)


def _market_tickers(
    expected: list[str],
    watchlist: list[str],
    broker: dict[str, Any],
    funds: Sequence[FundListingIdentity],
    market: dict[str, Any] | None,
) -> list[str]:
    published = (market or {}).get("fund_listings")
    if not isinstance(published, dict):
        return expected
    aliases = {}
    for symbol in set(expected) - set(watchlist):
        if "." in symbol or us_fund(symbol):
            continue
        matches = [fund for fund in funds if fund.symbol == symbol]
        if len(matches) != 1:
            continue
        fund = matches[0]
        row = published.get(fund.ticker)
        if not fund.isin or not fund.mic or not isinstance(row, dict):
            continue
        if (row.get("isin"), row.get("mic")) != (fund.isin, fund.mic):
            continue
        positions = [
            position
            for account in broker["accounts"].values()
            for position in account.get("positions") or ()
            if position_research_ticker(position) == symbol
        ]
        if positions and all(
            isinstance(position, dict)
            and position.get("isin") == fund.isin
            and (position.get("mic") or fund.mic) == fund.mic
            for position in positions
        ):
            aliases[symbol] = fund.ticker
    return sorted({aliases.get(ticker, ticker) for ticker in expected})


def _non_equity_tickers(
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    market_payload: dict[str, Any] | None,
    candidate_tickers: Iterable[str],
) -> tuple[set[str], list[FundListingIdentity]]:
    candidates = {str(t).strip().upper() for t in candidate_tickers if str(t).strip()}
    non_equities = {ticker for ticker in candidates if us_fund(ticker)}
    if latest is None:
        return non_equities, []

    if isinstance(market_payload, dict):
        fund_listings = market_payload.get("fund_listings")
        fl_set: set[str] = set()
        if isinstance(fund_listings, dict):
            fl_set = {str(k).strip().upper() for k in fund_listings if str(k).strip()}
            non_equities.update(fl_set)
        technical_section = market_payload.get("technical")
        if isinstance(technical_section, dict):
            for row in technical_section.get("rows") or ():
                if _row_is_fund(row):
                    ticker = str(row.get("ticker") or row.get("t") or "").strip().upper()
                    if ticker:
                        non_equities.add(ticker)
        raw_equity = market_payload.get("equity_tickers")
        raw_tickers = market_payload.get("tickers")
        if isinstance(raw_equity, list) and isinstance(raw_tickers, list):
            eq_set = {str(t).strip().upper() for t in raw_equity if str(t).strip()}
            tk_set = {str(t).strip().upper() for t in raw_tickers if str(t).strip()}
            if not isinstance(fund_listings, dict) or (eq_set | fl_set) >= tk_set:
                non_equities.update(tk_set - eq_set)

    tech_ref = refs.get("research/technical.json")
    if tech_ref is not None and not isinstance(
        market_payload.get("technical") if isinstance(market_payload, dict) else None, dict
    ):
        tech_payload, tech_bad = _read_cached_json(store, latest, tech_ref)
        if not tech_bad and isinstance(tech_payload, dict):
            for row in tech_payload.get("rows") or ():
                if _row_is_fund(row):
                    ticker = str(row.get("ticker") or row.get("t") or "").strip().upper()
                    if ticker:
                        non_equities.add(ticker)

    listings: list[FundListingIdentity] = []
    catalog: CatalogSecurityMaster | None = None
    master_ref = refs.get(SECURITY_MASTER_KEY)
    if master_ref is not None:
        raw_master, master_bad = _read_cached_json(store, latest, master_ref)
        if not master_bad and isinstance(raw_master, dict):
            try:
                catalog = CatalogSecurityMaster(SecurityMasterCatalog.model_validate(raw_master))
            except (KeyError, TypeError, ValueError):
                catalog = None
    if catalog is not None:
        for ticker in candidates:
            if known_fund(catalog, ticker):
                non_equities.add(ticker)
        broker_ref = refs.get(BROKER_SNAPSHOT_KEY)
        lookthrough_ref = refs.get(LOOKTHROUGH_KEY)
        etf_ref = refs.get(ETF_SUMMARY_KEY)
        if broker_ref is not None and etf_ref is not None:
            broker_payload, broker_bad = _read_cached_json(store, latest, broker_ref)
            lookthrough_payload, lookthrough_bad = _read_cached_json(store, latest, lookthrough_ref)
            etf_payload, etf_bad = _read_cached_json(store, latest, etf_ref)
            if (
                not broker_bad
                and not lookthrough_bad
                and not etf_bad
                and isinstance(broker_payload, dict)
                and isinstance(etf_payload, dict)
            ):
                try:
                    funds = held_fund_positions(
                        broker_payload,
                        lookthrough_payload if isinstance(lookthrough_payload, dict) else {},
                        ETFPortfolio.model_validate(etf_payload).funds,
                        catalog,
                    )
                except (KeyError, TypeError, ValueError):
                    funds = {}
                listings = list(funds)
                for listing in funds:
                    non_equities.add(listing.ticker.upper())
                    if listing.symbol and not us_fund(listing.symbol):
                        non_equities.add(listing.symbol.upper())

    return non_equities, listings


def _read_preferences_metadata(
    preferences: Any,
) -> tuple[datetime | None, dict[str, datetime], bool | None]:
    """Read automation, broker-integration timestamps, and assistant toggle read-only."""

    if preferences is None:
        return None, {}, None
    automation_updated: datetime | None = None
    get_auto = getattr(preferences, "get_automation_preferences", None)
    if callable(get_auto):
        try:
            auto = get_auto()
            automation_updated = parse_utc_timestamp(getattr(auto, "updated_at", None))
        except Exception:
            automation_updated = None

    profile_updated: dict[str, datetime] = {}
    list_int = getattr(preferences, "list_integrations", None)
    if callable(list_int):
        try:
            for item in list_int():
                if getattr(item, "provider", None) != "trading212":
                    continue
                profile = getattr(item, "profile", None)
                updated = parse_utc_timestamp(getattr(item, "updated_at", None))
                if isinstance(profile, str) and profile in _CODE_BY_PROFILE and updated is not None:
                    profile_updated[profile] = updated
        except Exception:
            profile_updated = {}

    assistant_flag: bool | None = None
    get_profile = getattr(preferences, "get_profile", None)
    if callable(get_profile):
        try:
            assistant_flag = bool(getattr(get_profile(), "assistant_enabled", False))
        except Exception:
            assistant_flag = None

    return automation_updated, profile_updated, assistant_flag


def _provider_news_indices() -> list[str]:
    return sorted(
        {
            str(spec.symbol).strip().upper()
            for spec in INDEX_REGISTRY.values()
            if getattr(spec, "symbol", None) and getattr(spec, "rights", None) == "provider-terms"
        }
    )


def _eval_broker_live(
    *,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    profiles: tuple[str, ...],
    enabled: bool,
    interval_seconds: int,
    timezone: str,
    window_start: str,
    window_end: str,
    weekdays: list[int],
    now: datetime,
    source_enabled_at: datetime | None = None,
    profile_enrolled_at: dict[str, datetime] | None = None,
    scheduler: Any = None,
) -> SourceFreshness:
    spec = SourceFreshnessSpec(
        source_id="broker_live",
        grace_seconds=_publication_grace(scheduler, now, live=True) if enabled else 0,
        channel="live",
        tier="core",
        enabled=enabled,
        schedule_kind="interval",
        expected_interval_seconds=max(1, interval_seconds),
        timezone=timezone,
        window_start=window_start,
        window_end=window_end,
        weekdays=weekdays,
    )
    if not enabled or not profiles:
        return evaluate_source_freshness(spec, (), now)
    enrolled_map = profile_enrolled_at or {}
    if latest is None:
        lines: list[SourceLineObservation] = []
        for profile in profiles:
            enrolled = _newest_timestamp(
                _valid_enrollment(enrolled_map.get(profile), now),
                _valid_enrollment(source_enabled_at, now),
            )
            failed_at, fail_reason, active_deadline = _scheduler_attempt_outcome(
                scheduler,
                enrolled_at=enrolled,
                now=now,
                interval_seconds=interval_seconds,
                timezone=timezone,
                window_start=window_start,
                no_snapshot=True,
                profile=profile,
                stage_name="broker.sync",
            )
            first_due = _first_due_interval(
                enrolled,
                interval_seconds,
                timezone=timezone,
                window_start=window_start,
                window_end=window_end,
                weekdays=weekdays,
                now=now,
                scheduler=scheduler,
            )
            if active_deadline is not None:
                first_due = _newest_timestamp(first_due, active_deadline)
            awaiting = failed_at is None and first_due is not None and now < first_due
            lines.append(
                SourceLineObservation(
                    key=profile,
                    public=False,
                    last_attempt_at=failed_at,
                    availability=(
                        "error"
                        if fail_reason == "fetch_error"
                        else ("unknown" if awaiting else "missing")
                    ),
                    error_reason=(
                        fail_reason
                        if failed_at is not None
                        else (None if awaiting else "snapshot_missing")
                    ),
                    first_due_at=first_due,
                )
            )
        return evaluate_source_freshness(spec, lines, now)

    live_ref = refs.get("account/intraday/broker_values.json")
    canonical_ref = refs.get("account/broker_snapshot_metrics.json")
    live_payload, live_bad = _read_cached_json(store, latest, live_ref)
    canonical_payload, canonical_bad = _read_cached_json(store, latest, canonical_ref)
    live_generated = parse_utc_timestamp(live_ref.generated_at) if live_ref is not None else None
    canonical_generated = (
        parse_utc_timestamp(canonical_ref.generated_at) if canonical_ref is not None else None
    )
    lines = []
    for profile in profiles:
        code = _CODE_BY_PROFILE[profile]
        raw_live_at, raw_live_bad, raw_live_gen = _raw_broker_observed(
            store, latest, refs, profile, intraday=True
        )
        raw_full_at, raw_full_bad, raw_full_gen = _raw_broker_observed(
            store, latest, refs, profile, intraday=False
        )
        observed = _newest_timestamp(
            _account_observed(live_payload, code),
            _account_observed(canonical_payload, code),
            raw_live_at,
            raw_full_at,
        )
        unreadable = (
            live_bad or raw_live_bad or ((canonical_bad or raw_full_bad) and observed is None)
        )
        last_artifact_at = _newest_timestamp(
            live_generated, canonical_generated, raw_live_gen, raw_full_gen
        )
        first_due: datetime | None = None
        sched_failed_at: datetime | None = None
        sched_fail_reason: FreshnessReasonCode | None = None
        if observed is None and not unreadable:
            profile_at = _valid_enrollment(enrolled_map.get(profile), now)
            fallback_at = (
                _valid_enrollment(source_enabled_at, now) if last_artifact_at is None else None
            )
            enrolled = _newest_timestamp(profile_at, fallback_at)
            if enrolled is not None and (last_artifact_at is None or enrolled > last_artifact_at):
                sched_failed_at, sched_fail_reason, active_deadline = _scheduler_attempt_outcome(
                    scheduler,
                    enrolled_at=enrolled,
                    now=now,
                    interval_seconds=interval_seconds,
                    timezone=timezone,
                    window_start=window_start,
                    after_artifact_at=last_artifact_at,
                    profile=profile,
                    stage_name="broker.sync",
                )
                first_due = _first_due_interval(
                    enrolled,
                    interval_seconds,
                    timezone=timezone,
                    window_start=window_start,
                    window_end=window_end,
                    weekdays=weekdays,
                    now=now,
                    scheduler=scheduler,
                )
                if active_deadline is not None:
                    first_due = _newest_timestamp(first_due, active_deadline)
        awaiting = (
            observed is None
            and not unreadable
            and sched_failed_at is None
            and first_due is not None
            and now < first_due
        )
        lines.append(
            SourceLineObservation(
                key=profile,
                public=False,
                last_attempt_at=(
                    _newest_timestamp(
                        live_generated, raw_live_gen, canonical_generated, raw_full_gen, observed
                    )
                    if unreadable
                    else sched_failed_at
                ),
                last_success_at=observed,
                data_as_of=observed,
                ever_succeeded=observed is not None,
                availability=(
                    "error"
                    if (unreadable or sched_fail_reason == "fetch_error")
                    else ("available" if observed else ("unknown" if awaiting else "missing"))
                ),
                error_reason="artifact_unreadable" if unreadable else sched_fail_reason,
                first_due_at=first_due,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def _eval_broker_reconciliation(
    *,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    profiles: tuple[str, ...],
    enabled: bool,
    timezone: str,
    reconciliation_time: str,
    now: datetime,
    source_enabled_at: datetime | None = None,
    profile_enrolled_at: dict[str, datetime] | None = None,
    scheduler: Any = None,
) -> SourceFreshness:
    spec = SourceFreshnessSpec(
        source_id="broker_reconciliation",
        grace_seconds=_publication_grace(scheduler, now, reconciliation_only=True)
        if enabled
        else 0,
        channel="main",
        tier="core",
        enabled=enabled,
        schedule_kind="local_times",
        expected_interval_seconds=max_local_slot_gap_seconds(now, timezone, (reconciliation_time,)),
        timezone=timezone,
        local_times=[reconciliation_time],
    )
    if not enabled or not profiles:
        return evaluate_source_freshness(spec, (), now)
    enrolled_map = profile_enrolled_at or {}
    if latest is None:
        lines: list[SourceLineObservation] = []
        for profile in profiles:
            enrolled = _newest_timestamp(
                _valid_enrollment(enrolled_map.get(profile), now),
                _valid_enrollment(source_enabled_at, now),
            )
            failed_at, fail_reason, _ = _scheduler_attempt_outcome(
                scheduler,
                enrolled_at=enrolled,
                now=now,
                no_snapshot=True,
                reconciliation_only=True,
                profile=profile,
                stage_name="broker.sync",
            )
            first_due = _first_due_local(enrolled, timezone, (reconciliation_time,), now)
            awaiting = failed_at is None and first_due is not None and now < first_due
            lines.append(
                SourceLineObservation(
                    key=profile,
                    public=False,
                    last_attempt_at=failed_at,
                    availability=(
                        "error"
                        if fail_reason == "fetch_error"
                        else ("unknown" if awaiting else "missing")
                    ),
                    error_reason=(
                        fail_reason
                        if failed_at is not None
                        else (None if awaiting else "snapshot_missing")
                    ),
                    first_due_at=first_due,
                )
            )
        return evaluate_source_freshness(spec, lines, now)
    canonical_ref = refs.get("account/broker_snapshot_metrics.json")
    canonical_payload, canonical_bad = _read_cached_json(store, latest, canonical_ref)
    canonical_generated = (
        parse_utc_timestamp(canonical_ref.generated_at) if canonical_ref is not None else None
    )
    lines = []
    for profile in profiles:
        code = _CODE_BY_PROFILE[profile]
        raw_full_at, raw_full_bad, raw_full_gen = _raw_broker_observed(
            store, latest, refs, profile, intraday=False
        )
        observed = _newest_timestamp(
            _account_observed(canonical_payload, code),
            raw_full_at,
        )
        unreadable = canonical_bad or raw_full_bad
        last_artifact_at = _newest_timestamp(canonical_generated, raw_full_gen)
        first_due: datetime | None = None
        sched_failed_at: datetime | None = None
        sched_fail_reason: FreshnessReasonCode | None = None
        if observed is None and not unreadable:
            profile_at = _valid_enrollment(enrolled_map.get(profile), now)
            fallback_at = (
                _valid_enrollment(source_enabled_at, now) if last_artifact_at is None else None
            )
            enrolled = _newest_timestamp(profile_at, fallback_at)
            if enrolled is not None and (last_artifact_at is None or enrolled > last_artifact_at):
                sched_failed_at, sched_fail_reason, _ = _scheduler_attempt_outcome(
                    scheduler,
                    enrolled_at=enrolled,
                    now=now,
                    after_artifact_at=last_artifact_at,
                    reconciliation_only=True,
                    profile=profile,
                    stage_name="broker.sync",
                )
                first_due = _first_due_local(enrolled, timezone, (reconciliation_time,), now)
        awaiting = (
            observed is None
            and not unreadable
            and sched_failed_at is None
            and first_due is not None
            and now < first_due
        )
        lines.append(
            SourceLineObservation(
                key=profile,
                public=False,
                last_attempt_at=(
                    _newest_timestamp(last_artifact_at, observed) if unreadable else sched_failed_at
                ),
                last_success_at=observed,
                data_as_of=observed,
                ever_succeeded=observed is not None,
                availability=(
                    "error"
                    if (unreadable or sched_fail_reason == "fetch_error")
                    else ("available" if observed else ("unknown" if awaiting else "missing"))
                ),
                error_reason="artifact_unreadable" if unreadable else sched_fail_reason,
                first_due_at=first_due,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def _eval_performance(
    *,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    profiles: tuple[str, ...],
    enabled: bool,
    interval_seconds: int,
    timezone: str,
    window_start: str = "00:00",
    window_end: str = "00:00",
    weekdays: Sequence[int] = (1, 2, 3, 4, 5, 6, 7),
    now: datetime,
    source_enabled_at: datetime | None = None,
    profile_enrolled_at: dict[str, datetime] | None = None,
    scheduler: Any = None,
) -> SourceFreshness:
    spec = SourceFreshnessSpec(
        source_id="performance",
        grace_seconds=_publication_grace(scheduler, now) if enabled else 0,
        channel="main",
        tier="core",
        enabled=enabled,
        schedule_kind="interval",
        expected_interval_seconds=max(1, interval_seconds),
        timezone=timezone,
    )
    if not enabled or not profiles:
        return evaluate_source_freshness(spec, (), now)
    enrolled_map = profile_enrolled_at or {}
    if latest is None:
        lines: list[SourceLineObservation] = []
        for profile in profiles:
            enrolled = _newest_timestamp(
                _valid_enrollment(enrolled_map.get(profile), now),
                _valid_enrollment(source_enabled_at, now),
            )
            failed_at, fail_reason, active_deadline = _scheduler_attempt_outcome(
                scheduler,
                enrolled_at=enrolled,
                now=now,
                interval_seconds=interval_seconds,
                timezone=timezone,
                window_start=window_start,
                no_snapshot=True,
                profile=profile,
                stage_name="accounts.performance",
            )
            first_due = _first_due_interval(
                enrolled,
                interval_seconds,
                timezone=timezone,
                window_start=window_start,
                window_end=window_end,
                weekdays=weekdays,
                now=now,
                scheduler=scheduler,
            )
            if active_deadline is not None:
                first_due = _newest_timestamp(first_due, active_deadline)
            awaiting = failed_at is None and first_due is not None and now < first_due
            lines.append(
                SourceLineObservation(
                    key=profile,
                    public=False,
                    last_attempt_at=failed_at,
                    availability=(
                        "error"
                        if fail_reason == "fetch_error"
                        else ("unknown" if awaiting else "missing")
                    ),
                    error_reason=(
                        fail_reason
                        if failed_at is not None
                        else (None if awaiting else "snapshot_missing")
                    ),
                    first_due_at=first_due,
                )
            )
        return evaluate_source_freshness(spec, lines, now)
    aggregate_ref = refs.get("account/synthetic_nav_metrics.json")
    aggregate_payload, aggregate_bad = _read_cached_json(store, latest, aggregate_ref)
    aggregate_generated = (
        parse_utc_timestamp(aggregate_ref.generated_at) if aggregate_ref is not None else None
    )
    lines = []
    for profile in profiles:
        code = _CODE_BY_PROFILE[profile]
        nav = refs.get(f"account/nav/daily_nav_{code.lower()}.csv")
        if nav is not None:
            for warning in nav.warnings:
                if not warning.startswith("stale_price:"):
                    continue
                ticker, _, day = warning.removeprefix("stale_price:").rpartition(":")
                close_date = _parse_date(day)
                if ticker and close_date is not None:
                    close = datetime.combine(close_date, time.min, UTC)
                    lines.append(
                        SourceLineObservation(
                            key=f"stale_price:{profile}:{ticker}",
                            last_success_at=close,
                            data_as_of=close,
                            expected_interval_seconds=7 * 86400,
                            grace_seconds=0,
                        )
                    )
        per_account_ref = refs.get(f"account/performance_{code.lower()}.json")
        per_account_generated = (
            parse_utc_timestamp(per_account_ref.generated_at)
            if per_account_ref is not None
            else None
        )
        per_account_present, per_account_bad = _verify_cached_json_readable(
            store, latest, per_account_ref
        )
        per_account_at = (
            per_account_generated if (per_account_present and not per_account_bad) else None
        )
        agg_at = (
            aggregate_generated
            if isinstance(aggregate_payload, dict) and code in aggregate_payload
            else None
        )
        observed = _newest_timestamp(per_account_at, agg_at)
        unreadable = aggregate_bad or per_account_bad
        last_artifact_at = _newest_timestamp(aggregate_generated, per_account_generated)
        first_due: datetime | None = None
        sched_failed_at: datetime | None = None
        sched_fail_reason: FreshnessReasonCode | None = None
        if observed is None and not unreadable:
            profile_at = _valid_enrollment(enrolled_map.get(profile), now)
            fallback_at = (
                _valid_enrollment(source_enabled_at, now) if last_artifact_at is None else None
            )
            enrolled = _newest_timestamp(profile_at, fallback_at)
            if enrolled is not None and (last_artifact_at is None or enrolled > last_artifact_at):
                sched_failed_at, sched_fail_reason, active_deadline = _scheduler_attempt_outcome(
                    scheduler,
                    enrolled_at=enrolled,
                    now=now,
                    interval_seconds=interval_seconds,
                    timezone=timezone,
                    window_start=window_start,
                    after_artifact_at=last_artifact_at,
                    profile=profile,
                    stage_name="accounts.performance",
                )
                first_due = _first_due_interval(
                    enrolled,
                    interval_seconds,
                    timezone=timezone,
                    window_start=window_start,
                    window_end=window_end,
                    weekdays=weekdays,
                    now=now,
                    scheduler=scheduler,
                )
                if active_deadline is not None:
                    first_due = _newest_timestamp(first_due, active_deadline)
        awaiting = (
            observed is None
            and not unreadable
            and sched_failed_at is None
            and first_due is not None
            and now < first_due
        )
        lines.append(
            SourceLineObservation(
                key=profile,
                public=False,
                last_attempt_at=(
                    _newest_timestamp(last_artifact_at, observed) if unreadable else sched_failed_at
                ),
                last_success_at=observed,
                data_as_of=observed,
                ever_succeeded=observed is not None,
                availability=(
                    "error"
                    if (unreadable or sched_fail_reason == "fetch_error")
                    else ("available" if observed else ("unknown" if awaiting else "missing"))
                ),
                error_reason="artifact_unreadable" if unreadable else sched_fail_reason,
                first_due_at=first_due,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def _research_dataset_clocks(
    store: Any,
    latest: SnapshotManifest,
    refs: dict[str, ArtifactInfo],
    *,
    artifact_key: str,
    coverage_name: str,
    nested_section: str | None = None,
) -> tuple[dict[str, dict[str, Any]], ArtifactInfo | None, bool]:
    ref = refs.get(artifact_key)
    if ref is None:
        return {}, None, False
    coverage_ref = refs.get("research/coverage.json")
    if coverage_ref is not None and nested_section is None:
        coverage_payload, coverage_bad = _read_cached_json(store, latest, coverage_ref)
        if not coverage_bad and isinstance(coverage_payload, dict):
            extracted: dict[str, dict[str, Any]] = {}
            for row in coverage_payload.get("rows") or ():
                if not isinstance(row, dict):
                    continue
                ticker = str(row.get("ticker") or "").strip().upper()
                datasets = row.get("datasets")
                if not ticker or not isinstance(datasets, dict):
                    continue
                clock = datasets.get(coverage_name)
                if isinstance(clock, dict):
                    extracted[ticker] = clock
            if extracted:
                present, body_bad = _verify_cached_json_readable(store, latest, ref)
                if body_bad:
                    return {}, ref, True
                if not present:
                    return {}, None, False
                return extracted, ref, False
    payload, unreadable = _read_cached_json(store, latest, ref)
    if unreadable or not isinstance(payload, dict):
        return {}, ref, unreadable
    section = payload.get(nested_section) if nested_section else payload
    if not isinstance(section, dict):
        section = payload
    generated = ref.generated_at.isoformat() if ref.generated_at is not None else None
    raw_clocks = row_clocks(section, generated_at=generated)
    clocks = {str(k).strip().upper(): v for k, v in raw_clocks.items() if str(k).strip()}
    for raw_ticker in section.get("tickers") or payload.get("tickers") or ():
        ticker = str(raw_ticker).strip().upper()
        if ticker and ticker not in clocks:
            clocks[ticker] = {
                "state": "missing",
                "reason": "empty",
                "lastAttemptAt": section.get("generated_at")
                or payload.get("generated_at")
                or generated,
            }
    return clocks, ref, False


def _missing_research_lines(
    *,
    source_id: str,
    universe: Sequence[str],
    added_at_by_ticker: dict[str, datetime | None],
    source_enabled_at: datetime | None,
    timezone: str,
    local_times: Sequence[str],
    now: datetime,
    missing_reason: FreshnessReasonCode,
    scheduler: Any = None,
    no_snapshot: bool = False,
) -> list[SourceLineObservation]:
    if not universe:
        failed_at, fail_reason, _ = _scheduler_attempt_outcome(
            scheduler,
            enrolled_at=source_enabled_at,
            now=now,
            no_snapshot=no_snapshot,
        )
        first_due = _first_due_local(
            source_enabled_at, timezone, local_times, now, scheduler=scheduler
        )
        awaiting = failed_at is None and first_due is not None and now < first_due
        return [
            SourceLineObservation(
                key=source_id,
                public=False,
                last_attempt_at=failed_at,
                availability=(
                    "error"
                    if fail_reason == "fetch_error"
                    else ("unknown" if awaiting else "missing")
                ),
                error_reason=(
                    fail_reason if failed_at is not None else (None if awaiting else missing_reason)
                ),
                first_due_at=first_due,
            )
        ]
    lines: list[SourceLineObservation] = []
    for ticker in universe:
        enrolled = _valid_enrollment(added_at_by_ticker.get(ticker), now) or _valid_enrollment(
            source_enabled_at, now
        )
        failed_at, fail_reason, _ = _scheduler_attempt_outcome(
            scheduler,
            enrolled_at=enrolled,
            now=now,
            no_snapshot=no_snapshot,
            ticker=ticker,
        )
        first_due = _first_due_local(enrolled, timezone, local_times, now, scheduler=scheduler)
        awaiting = failed_at is None and first_due is not None and now < first_due
        lines.append(
            SourceLineObservation(
                key=ticker,
                public=False,
                last_attempt_at=failed_at,
                availability=(
                    "error"
                    if fail_reason == "fetch_error"
                    else ("unknown" if awaiting else "missing")
                ),
                error_reason=(
                    fail_reason if failed_at is not None else (None if awaiting else missing_reason)
                ),
                first_due_at=first_due,
            )
        )
    return lines


def _eval_research_dataset(
    *,
    source_id: str,
    tier: str,
    artifact_key: str,
    coverage_name: str,
    nested_section: str | None,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    expected_tickers: list[str],
    enabled: bool,
    timezone: str,
    local_times: list[str],
    now: datetime,
    universe_known: bool = False,
    excluded_tickers: set[str] | None = None,
    added_at_by_ticker: dict[str, datetime | None] | None = None,
    source_enabled_at: datetime | None = None,
    scheduler: Any = None,
) -> SourceFreshness:
    spec = SourceFreshnessSpec(
        source_id=source_id,
        grace_seconds=_publication_grace(scheduler, now) if enabled else 0,
        channel="main",
        tier="core" if tier == "core" else "optional",
        enabled=enabled,
        schedule_kind="local_times",
        expected_interval_seconds=max_local_slot_gap_seconds(now, timezone, local_times),
        timezone=timezone,
        local_times=local_times,
    )
    if not enabled:
        return evaluate_source_freshness(spec, (), now)
    normalized_expected = sorted(
        {str(ticker).strip().upper() for ticker in expected_tickers if str(ticker).strip()}
    )
    added_map = added_at_by_ticker or {}
    if latest is None:
        if universe_known and not normalized_expected:
            return evaluate_source_freshness(spec, (), now)
        return evaluate_source_freshness(
            spec,
            _missing_research_lines(
                source_id=source_id,
                universe=normalized_expected,
                added_at_by_ticker=added_map,
                source_enabled_at=source_enabled_at,
                timezone=timezone,
                local_times=local_times,
                now=now,
                missing_reason="snapshot_missing",
                scheduler=scheduler,
                no_snapshot=True,
            ),
            now,
        )
    clocks, ref, unreadable = _research_dataset_clocks(
        store,
        latest,
        refs,
        artifact_key=artifact_key,
        coverage_name=coverage_name,
        nested_section=nested_section,
    )
    if ref is None:
        if universe_known and not normalized_expected:
            return evaluate_source_freshness(spec, (), now)
        return evaluate_source_freshness(
            spec,
            _missing_research_lines(
                source_id=source_id,
                universe=normalized_expected,
                added_at_by_ticker=added_map,
                source_enabled_at=source_enabled_at,
                timezone=timezone,
                local_times=local_times,
                now=now,
                missing_reason="artifact_missing",
                scheduler=scheduler,
            ),
            now,
        )
    if unreadable:
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key=source_id,
                    public=False,
                    last_attempt_at=parse_utc_timestamp(ref.generated_at),
                    availability="error",
                    error_reason="artifact_unreadable",
                )
            ],
            now,
        )
    ref_generated = parse_utc_timestamp(ref.generated_at)
    if universe_known:
        universe = normalized_expected
        if not universe:
            return evaluate_source_freshness(spec, (), now)
    else:
        excluded = excluded_tickers or set()
        clock_keys = {k for k in clocks if k not in excluded}
        universe = sorted(set(normalized_expected) | clock_keys)
    if not universe:
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key=source_id,
                    public=False,
                    last_attempt_at=ref_generated,
                    last_success_at=None if ref.warnings else ref_generated,
                    data_as_of=parse_utc_timestamp(ref.data_as_of) or ref_generated,
                    empty_response=bool(ref.warnings),
                    availability="error" if ref.warnings else "available",
                    error_reason="fetch_error" if ref.warnings else None,
                )
            ],
            now,
        )
    lines: list[SourceLineObservation] = []
    for ticker in universe:
        clock = clocks.get(ticker)
        if not isinstance(clock, dict):
            added_at = _valid_enrollment(added_map.get(ticker), now)
            if added_at is not None and (ref_generated is None or added_at > ref_generated):
                failed_at, fail_reason, _ = _scheduler_attempt_outcome(
                    scheduler,
                    enrolled_at=added_at,
                    now=now,
                    after_artifact_at=ref_generated,
                    ticker=ticker,
                )
                first_due = _first_due_local(
                    added_at, timezone, local_times, now, scheduler=scheduler
                )
                awaiting = failed_at is None and first_due is not None and now < first_due
                lines.append(
                    SourceLineObservation(
                        key=ticker,
                        public=False,
                        last_attempt_at=failed_at,
                        availability=(
                            "error"
                            if fail_reason == "fetch_error"
                            else ("unknown" if awaiting else "missing")
                        ),
                        empty_response=False,
                        error_reason=fail_reason,
                        first_due_at=first_due,
                    )
                )
            else:
                lines.append(
                    SourceLineObservation(
                        key=ticker,
                        public=False,
                        last_attempt_at=ref_generated,
                        availability="missing",
                        empty_response=True,
                    )
                )
            continue
        state = str(clock.get("state") or "")
        reason_text = str(clock.get("reason") or "").lower()
        is_empty = "empty" in reason_text
        if state == "available":
            success_at = (
                parse_utc_timestamp(clock.get("lastSuccessfulAt"))
                or parse_utc_timestamp(clock.get("fetchedAt"))
                or ref_generated
            )
            lines.append(
                SourceLineObservation(
                    key=ticker,
                    public=False,
                    last_attempt_at=success_at,
                    last_success_at=success_at,
                    data_as_of=parse_utc_timestamp(clock.get("asOf")) or success_at,
                    ever_succeeded=success_at is not None,
                    availability="available" if success_at is not None else "unknown",
                )
            )
        elif state == "stale":
            success_at = parse_utc_timestamp(clock.get("lastSuccessfulAt")) or parse_utc_timestamp(
                clock.get("fetchedAt")
            )
            attempt_at = parse_utc_timestamp(clock.get("lastAttemptAt")) or ref_generated
            lines.append(
                SourceLineObservation(
                    key=ticker,
                    public=False,
                    last_attempt_at=attempt_at,
                    last_success_at=success_at,
                    data_as_of=parse_utc_timestamp(clock.get("asOf")) or success_at,
                    ever_succeeded=success_at is not None,
                    availability="error",
                    empty_response=is_empty,
                    error_reason=None if is_empty else "fetch_error",
                )
            )
        else:
            attempt_at = parse_utc_timestamp(clock.get("lastAttemptAt")) or ref_generated
            lines.append(
                SourceLineObservation(
                    key=ticker,
                    public=False,
                    last_attempt_at=attempt_at,
                    availability="missing" if is_empty else "error",
                    empty_response=is_empty,
                    error_reason=None if is_empty else "fetch_error",
                )
            )
    return evaluate_source_freshness(spec, lines, now)


def _eval_research_news(
    *,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    expected_tickers: list[str],
    enabled: bool,
    timezone: str,
    local_times: list[str],
    now: datetime,
    universe_known: bool = False,
    broker_known: bool = False,
    expected_indices: Iterable[str] = (),
    added_at_by_ticker: dict[str, datetime | None] | None = None,
    source_enabled_at: datetime | None = None,
    scheduler: Any = None,
) -> SourceFreshness:
    expected_interval = max(
        NEWS_CACHE_INTERVAL_SECONDS,
        max_local_slot_gap_seconds(now, timezone, local_times),
    )
    spec = SourceFreshnessSpec(
        source_id="research_news",
        channel="main",
        tier="optional",
        enabled=enabled,
        schedule_kind="local_times",
        expected_interval_seconds=expected_interval,
        cache_interval_seconds=NEWS_CACHE_INTERVAL_SECONDS,
        timezone=timezone,
        local_times=local_times,
    )
    if not enabled:
        return evaluate_source_freshness(spec, (), now)
    exp_tickers = sorted(
        {str(ticker).strip().upper() for ticker in expected_tickers if str(ticker).strip()}
    )
    index_set = {str(symbol).strip().upper() for symbol in expected_indices if str(symbol).strip()}
    combined_expected = sorted(set(exp_tickers) | index_set)
    added_map = added_at_by_ticker or {}

    if latest is None:
        if universe_known and not combined_expected:
            return evaluate_source_freshness(spec, (), now)
        return evaluate_source_freshness(
            spec,
            _missing_research_lines(
                source_id="research_news",
                universe=combined_expected,
                added_at_by_ticker=added_map,
                source_enabled_at=source_enabled_at,
                timezone=timezone,
                local_times=local_times,
                now=now,
                missing_reason="snapshot_missing",
                scheduler=scheduler,
                no_snapshot=True,
            ),
            now,
        )
    ref = refs.get(NEWS_STATUS_KEY) or refs.get(NEWS_KEY)
    if ref is None:
        if universe_known and not combined_expected:
            return evaluate_source_freshness(spec, (), now)
        return evaluate_source_freshness(
            spec,
            _missing_research_lines(
                source_id="research_news",
                universe=combined_expected,
                added_at_by_ticker=added_map,
                source_enabled_at=source_enabled_at,
                timezone=timezone,
                local_times=local_times,
                now=now,
                missing_reason="artifact_missing",
                scheduler=scheduler,
            ),
            now,
        )
    payload, unreadable = _read_cached_json(store, latest, ref)
    content_ref = refs.get(NEWS_KEY) if ref.key == NEWS_STATUS_KEY else None
    content_present, content_bad = (
        _verify_cached_json_readable(store, latest, content_ref)
        if content_ref is not None
        else (True, False)
    )
    if (
        unreadable
        or not isinstance(payload, dict)
        or content_bad
        or (content_ref is not None and not content_present)
    ):
        attempt_ts = _newest_timestamp(
            parse_utc_timestamp(ref.generated_at),
            parse_utc_timestamp(content_ref.generated_at) if content_ref is not None else None,
        )
        is_corrupt = unreadable or content_bad or not isinstance(payload, dict)
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key="research_news",
                    public=False,
                    last_attempt_at=attempt_ts,
                    availability="error" if is_corrupt else "missing",
                    error_reason="artifact_unreadable" if is_corrupt else "artifact_missing",
                )
            ],
            now,
        )
    ref_generated = parse_utc_timestamp(ref.generated_at)
    rows = payload.get("securities")
    securities = (
        {str(k).strip().upper(): v for k, v in rows.items() if str(k).strip()}
        if isinstance(rows, dict)
        else {}
    )
    warning_set = {str(w).strip().upper() for w in (ref.warnings or ()) if str(w).strip()}
    if universe_known:
        if not broker_known:
            extra_warnings = {
                w for w in warning_set if w in securities or TICKER_PATTERN.fullmatch(w)
            }
            extra_errors = {
                k
                for k, v in securities.items()
                if isinstance(v, dict)
                and (bool(v.get("error")) or parse_utc_timestamp(v.get("as_of")) is None)
                and TICKER_PATTERN.fullmatch(k)
            }
            keys = sorted(set(combined_expected) | extra_warnings | extra_errors)
        else:
            keys = combined_expected
    else:
        research_symbols: set[str] = set()
        if not exp_tickers:
            raw_symbols = payload.get("research_symbols")
            if raw_symbols is None and ref.key == NEWS_STATUS_KEY and NEWS_KEY in refs:
                content_payload, content_bad = _read_cached_json(store, latest, refs.get(NEWS_KEY))
                if not content_bad and isinstance(content_payload, dict):
                    raw_symbols = content_payload.get("research_symbols")
            if isinstance(raw_symbols, list):
                research_symbols = {str(s).strip().upper() for s in raw_symbols if str(s).strip()}
        keys = sorted(
            set(combined_expected) | research_symbols | set(securities.keys()) | warning_set
        )
    if not keys:
        return evaluate_source_freshness(spec, (), now)

    lines: list[SourceLineObservation] = []
    for key in keys:
        is_index = key in index_set
        raw_row = securities.get(key)
        if not isinstance(raw_row, dict) and key not in warning_set:
            added_at = _valid_enrollment(added_map.get(key), now)
            if (
                not is_index
                and added_at is not None
                and (ref_generated is None or added_at > ref_generated)
            ):
                failed_at, fail_reason, _ = _scheduler_attempt_outcome(
                    scheduler,
                    enrolled_at=added_at,
                    now=now,
                    after_artifact_at=ref_generated,
                    ticker=key,
                )
                first_due = _first_due_local(
                    added_at, timezone, local_times, now, scheduler=scheduler
                )
                awaiting = failed_at is None and first_due is not None and now < first_due
                lines.append(
                    SourceLineObservation(
                        key=key,
                        public=False,
                        last_attempt_at=failed_at,
                        availability=(
                            "error"
                            if fail_reason == "fetch_error"
                            else ("unknown" if awaiting else "missing")
                        ),
                        empty_response=False,
                        error_reason=fail_reason,
                        first_due_at=first_due,
                    )
                )
            else:
                lines.append(
                    SourceLineObservation(
                        key=key,
                        public=is_index,
                        last_attempt_at=ref_generated,
                        availability="missing",
                        empty_response=True,
                    )
                )
            continue
        row = raw_row if isinstance(raw_row, dict) else {}
        checked_at = parse_utc_timestamp(row.get("checked_at")) or ref_generated
        as_of = parse_utc_timestamp(row.get("as_of"))
        err = row.get("error")
        has_error = bool(err) or key in warning_set
        error_reason: FreshnessReasonCode | None = None
        if err == "SparkRateLimited":
            error_reason = "rate_limited"
        elif has_error:
            error_reason = "fetch_error"
        lines.append(
            SourceLineObservation(
                key=key,
                public=is_index,
                last_attempt_at=checked_at,
                last_success_at=as_of,
                data_as_of=as_of,
                ever_succeeded=as_of is not None,
                availability="error" if has_error else ("available" if as_of else "missing"),
                empty_response=not has_error and as_of is None,
                error_reason=error_reason,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def _macro_supplement_keys(catalog_by_key: dict[str, CalendarSource], now: datetime) -> set[str]:
    supplements: set[str] = set()
    if "bok" in catalog_by_key:
        supplements.add("bok-2027")
    census = catalog_by_key.get("census")
    if census is not None:
        census_year = publisher_local_date(now, census.zone).year
        supplements.add(f"census-{census_year}")
    return supplements


def _eval_macro_calendar(
    *,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    enabled: bool,
    timezone: str,
    local_times: list[str],
    now: datetime,
    macro_catalog: Sequence[CalendarSource] | None = None,
    source_enabled_at: datetime | None = None,
    scheduler: Any = None,
) -> SourceFreshness:
    spec = SourceFreshnessSpec(
        source_id="macro_calendar",
        channel="main",
        tier="optional",
        enabled=enabled,
        schedule_kind="local_times",
        expected_interval_seconds=MACRO_EXPECTED_INTERVAL_SECONDS,
        cache_interval_seconds=MACRO_CACHE_INTERVAL_SECONDS,
        timezone=timezone,
        local_times=local_times,
    )
    if not enabled:
        return evaluate_source_freshness(spec, (), now)
    if latest is None:
        failed_at, fail_reason, _ = _scheduler_attempt_outcome(
            scheduler,
            enrolled_at=source_enabled_at,
            now=now,
            no_snapshot=True,
        )
        first_due = _first_due_local(
            source_enabled_at, timezone, local_times, now, scheduler=scheduler
        )
        awaiting = failed_at is None and first_due is not None and now < first_due
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key="macro_calendar",
                    public=True,
                    last_attempt_at=failed_at,
                    availability=(
                        "error"
                        if fail_reason == "fetch_error"
                        else ("unknown" if awaiting else "missing")
                    ),
                    error_reason=(
                        fail_reason
                        if failed_at is not None
                        else (None if awaiting else "snapshot_missing")
                    ),
                    first_due_at=first_due,
                )
            ],
            now,
        )
    ref = refs.get(MACRO_STATUS_KEY) or refs.get(MACRO_KEY)
    if ref is None:
        failed_at, fail_reason, _ = _scheduler_attempt_outcome(
            scheduler,
            enrolled_at=source_enabled_at,
            now=now,
        )
        first_due = _first_due_local(
            source_enabled_at, timezone, local_times, now, scheduler=scheduler
        )
        awaiting = failed_at is None and first_due is not None and now < first_due
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key="macro_calendar",
                    public=True,
                    last_attempt_at=failed_at,
                    availability=(
                        "error"
                        if fail_reason == "fetch_error"
                        else ("unknown" if awaiting else "missing")
                    ),
                    error_reason=(
                        fail_reason
                        if failed_at is not None
                        else (None if awaiting else "artifact_missing")
                    ),
                    first_due_at=first_due,
                )
            ],
            now,
        )
    payload, unreadable = _read_cached_json(store, latest, ref)
    content_ref = refs.get(MACRO_KEY) if ref.key == MACRO_STATUS_KEY else None
    content_present, content_bad = (
        _verify_cached_json_readable(store, latest, content_ref)
        if content_ref is not None
        else (True, False)
    )
    if (
        unreadable
        or not isinstance(payload, dict)
        or content_bad
        or (content_ref is not None and not content_present)
    ):
        attempt_ts = _newest_timestamp(
            parse_utc_timestamp(ref.generated_at),
            parse_utc_timestamp(content_ref.generated_at) if content_ref is not None else None,
        )
        is_corrupt = unreadable or content_bad or not isinstance(payload, dict)
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key="macro_calendar",
                    public=True,
                    last_attempt_at=attempt_ts,
                    availability="error" if is_corrupt else "missing",
                    error_reason="artifact_unreadable" if is_corrupt else "artifact_missing",
                )
            ],
            now,
        )
    ref_generated = parse_utc_timestamp(ref.generated_at)
    active_catalog = list(macro_catalog) if macro_catalog is not None else sources_for_instant(now)
    catalog_by_key = {entry.key: entry for entry in active_catalog}
    supplement_keys = _macro_supplement_keys(catalog_by_key, now)

    raw_sources = payload.get("sources")
    sources_map = raw_sources if isinstance(raw_sources, dict) else {}
    warning_set = {str(w) for w in (ref.warnings or ()) if str(w)}
    active_supplements = (set(sources_map.keys()) | warning_set) & supplement_keys
    extra_warnings = {
        key for key in warning_set if not key.startswith("fedmonth-") and key not in catalog_by_key
    }
    keys = sorted(set(catalog_by_key.keys()) | active_supplements | extra_warnings)
    if not keys:
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key="macro_calendar",
                    public=True,
                    last_attempt_at=ref_generated,
                    availability="missing",
                    empty_response=True,
                )
            ],
            now,
        )
    lines: list[SourceLineObservation] = []
    for key in keys:
        catalog_entry = catalog_by_key.get(key)
        raw_row = sources_map.get(key)
        if not isinstance(raw_row, dict) and key not in warning_set:
            publish_start = catalog_entry.publish_period_start if catalog_entry else None
            zone = catalog_entry.zone if catalog_entry else None
            interval = (
                catalog_entry.expected_interval_seconds
                if catalog_entry is not None and catalog_entry.expected_interval_seconds > 0
                else MACRO_EXPECTED_INTERVAL_SECONDS
            )
            if key.startswith("fedmonth-") and publish_start is not None:
                rollover_day = (publish_start - timedelta(days=1)).replace(day=1)
                rollover_utc = publish_period_start_utc(rollover_day, zone)
                if rollover_utc <= now and (ref_generated is None or rollover_utc > ref_generated):
                    first_due = next_local_slot(rollover_utc, timezone, local_times)
                    awaiting = first_due is not None and now < first_due
                    lines.append(
                        SourceLineObservation(
                            key=key,
                            public=True,
                            publisher=catalog_entry.publisher if catalog_entry else None,
                            expected_interval_seconds=interval,
                            last_attempt_at=None,
                            availability="unknown" if awaiting else "missing",
                            publish_period_start=publish_start,
                            publish_timezone=zone,
                            first_due_at=first_due,
                        )
                    )
                    continue
            lines.append(
                SourceLineObservation(
                    key=key,
                    public=True,
                    publisher=catalog_entry.publisher if catalog_entry else None,
                    expected_interval_seconds=interval,
                    last_attempt_at=ref_generated,
                    availability="missing",
                    publish_period_start=publish_start,
                    publish_timezone=zone,
                    empty_response=True,
                )
            )
            continue

        row = raw_row if isinstance(raw_row, dict) else {}
        checked_at = parse_utc_timestamp(row.get("checked_at")) or ref_generated
        as_of = parse_utc_timestamp(row.get("as_of"))
        ever_succeeded = bool(row.get("ever_succeeded") or as_of is not None)
        raw_status = row.get("http_status")
        http_status = (
            raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
        )
        raw_availability = row.get("availability")
        has_error = bool(row.get("error")) or key in warning_set
        availability: FreshnessAvailability
        if isinstance(raw_availability, str) and raw_availability in _VALID_AVAILABILITIES:
            availability = raw_availability  # type: ignore[assignment]
        elif http_status == 404 and ever_succeeded:
            availability = "missing_after_available"
        elif http_status == 404:
            availability = "missing"
        elif has_error:
            availability = "error"
        elif as_of is not None:
            availability = "available"
        else:
            availability = "unknown"

        error_reason: FreshnessReasonCode | None = None
        if availability == "not_yet_published" and not ever_succeeded:
            error_reason = None
        elif has_error and http_status != 404:
            error_reason = "fetch_error"

        raw_interval = row.get("expected_interval_seconds")
        line_interval = (
            raw_interval
            if isinstance(raw_interval, int)
            and not isinstance(raw_interval, bool)
            and raw_interval > 0
            else (
                catalog_entry.expected_interval_seconds
                if catalog_entry is not None and catalog_entry.expected_interval_seconds > 0
                else MACRO_EXPECTED_INTERVAL_SECONDS
            )
        )
        row_zone = row.get("zone")
        publish_zone = (
            row_zone
            if isinstance(row_zone, str) and row_zone
            else (catalog_entry.zone if catalog_entry else None)
        )
        publish_start = _parse_date(row.get("publish_period_start")) or (
            catalog_entry.publish_period_start if catalog_entry else None
        )
        publisher = (
            str(row["publisher"])
            if row.get("publisher")
            else (catalog_entry.publisher if catalog_entry else None)
        )
        lines.append(
            SourceLineObservation(
                key=str(key),
                public=True,
                publisher=publisher,
                expected_interval_seconds=line_interval,
                last_attempt_at=checked_at,
                last_success_at=as_of,
                data_as_of=as_of,
                ever_succeeded=ever_succeeded,
                availability=availability,
                http_status=http_status,
                publish_period_start=publish_start,
                publish_timezone=publish_zone,
                error_reason=error_reason,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def _load_alert_instruments_once(
    *,
    alert_monitor: Any,
    store: Any,
    latest: SnapshotManifest | None,
    refs: dict[str, ArtifactInfo],
    watchlist_items: Sequence[Any],
    watchlist_known: bool,
) -> tuple[list[Any], dict[str, tuple[Any, ...]]]:
    """Build lightweight alert instrument descriptors once without writing workspace files."""

    if alert_monitor is None or not getattr(alert_monitor, "enabled", False) or latest is None:
        return [], {}
    research = getattr(alert_monitor, "research", None)
    if research is None:
        return [], {}
    research_watchlist = getattr(research, "watchlist", None)
    if research_watchlist is not None:
        items, known = _watchlist_snapshot(research_watchlist)
        if not known and watchlist_known:
            items = list(watchlist_items)
        exchanges = {
            str(item.ticker).strip().upper(): watchlist_claims(
                str(item.ticker).strip().upper(),
                getattr(item, "exchange", "") or "",
                getattr(item, "bloomberg_ticker", "") or "",
                getattr(item, "exchange_source", None),
            )
            for item in items
            if getattr(item, "ticker", "")
        }
        if not items:
            return [], exchanges
        broker_payload, broker_bad = _read_cached_json(store, latest, refs.get(BROKER_SNAPSHOT_KEY))
        live_payload, live_bad = _read_cached_json(
            store, latest, refs.get("account/intraday/broker_values.json")
        )
        lookthrough_payload, lookthrough_bad = _read_cached_json(
            store, latest, refs.get(LOOKTHROUGH_KEY)
        )
        held_tickers: set[str] = set()
        if not broker_bad or not live_bad:
            from .research import _account_holdings, _position_fields

            combined = overlay_live_broker_snapshot(
                broker_payload if (not broker_bad and isinstance(broker_payload, dict)) else {},
                live_payload if (not live_bad and isinstance(live_payload, dict)) else {},
            )
            holdings = _account_holdings(
                combined,
                lookthrough_payload
                if (not lookthrough_bad and isinstance(lookthrough_payload, dict))
                else {},
            )
            for item in items:
                ticker = str(item.ticker).strip().upper()
                if ticker and _position_fields(holdings, item.ticker).get("held"):
                    held_tickers.add(ticker)
        descriptors = [
            SimpleNamespace(
                ticker=str(item.ticker).strip().upper(),
                exchange=getattr(item, "exchange", "") or "",
                exchange_source=getattr(item, "exchange_source", None),
                bloomberg_ticker=getattr(item, "bloomberg_ticker", "") or "",
                held=str(item.ticker).strip().upper() in held_tickers,
                added_at=parse_utc_timestamp(getattr(item, "added_at", None)),
            )
            for item in items
            if getattr(item, "ticker", "")
        ]
        return descriptors, exchanges

    if hasattr(research, "instruments"):
        try:
            return list(research.instruments(latest)), {}
        except Exception:
            return [], {}
    return [], {}


def _resolve_alert_item_calendar(
    ticker: str,
    item: Any | None,
    research: Any | None,
    latest: SnapshotManifest,
    exchanges: dict[str, tuple[Any, ...]],
) -> str | None:
    if item is None:
        return None
    pin_fn = getattr(research, "pin_listing", None)
    if callable(pin_fn):
        try:
            pinned = (
                pin_fn(ticker, latest, exchanges=exchanges) if exchanges else pin_fn(ticker, latest)
            )
        except (*_ARTIFACT_READ_ERRORS, FileNotFoundError, KeyError):
            pinned = None
        if pinned is not None:
            if pinned.base_venue.conflict:
                return None
            pinned_calendar = resolve_session_calendar(pinned.base_venue)
            if pinned_calendar:
                return pinned_calendar
    resolved = resolve_venue(
        ticker,
        *watchlist_claims(
            ticker,
            getattr(item, "exchange", "") or "",
            getattr(item, "bloomberg_ticker", "") or "",
            getattr(item, "exchange_source", None),
        ),
    )
    return resolve_session_calendar(resolved)


def _eval_alert_quotes(
    *,
    alert_monitor: Any,
    latest: SnapshotManifest | None,
    held_only: bool,
    calendar_provider: SessionCalendarProvider,
    clock_cache: dict[str, MarketClockState | None],
    now: datetime,
    instruments: Sequence[Any] | None = None,
    exchanges: dict[str, tuple[Any, ...]] | None = None,
    alert_state: dict[str, Any] | None = None,
    added_at_by_ticker: dict[str, datetime | None] | None = None,
) -> SourceFreshness:
    source_id = "alert_quotes_held" if held_only else "alert_quotes_watchlist"
    enabled = bool(alert_monitor is not None and getattr(alert_monitor, "enabled", False))
    interval = (
        getattr(alert_monitor, "held_interval_seconds", 300)
        if held_only
        else getattr(alert_monitor, "watchlist_interval_seconds", 900)
    )
    interval_seconds = max(1, int(interval))
    spec = SourceFreshnessSpec(
        source_id=source_id,
        channel="alerts",
        tier="core" if held_only else "optional",
        enabled=enabled,
        schedule_kind="exchange_session",
        expected_interval_seconds=interval_seconds,
        grace_seconds=min(interval_seconds, 90),
        market_hours_only=True,
    )
    if not enabled:
        return evaluate_source_freshness(spec, (), now)
    monitor_enabled_at = _valid_enrollment(
        parse_utc_timestamp(getattr(alert_monitor, "enabled_at", None)), now
    )
    if latest is None:
        state_no_snap = (
            alert_state
            if alert_state is not None
            else (alert_monitor.status() if hasattr(alert_monitor, "status") else {})
        )
        cycle_failed = isinstance(state_no_snap, dict) and state_no_snap.get("phase") == "error"
        failed_attempt = (
            parse_utc_timestamp(state_no_snap.get("lastAttemptAt")) if cycle_failed else None
        )
        first_due = _first_due_interval(monitor_enabled_at, interval_seconds, now=now)
        awaiting = not cycle_failed and first_due is not None and now < first_due
        return evaluate_source_freshness(
            spec,
            [
                SourceLineObservation(
                    key=source_id,
                    public=False,
                    last_attempt_at=failed_attempt,
                    availability=(
                        "error" if cycle_failed else ("unknown" if awaiting else "missing")
                    ),
                    error_reason=(
                        "fetch_error"
                        if cycle_failed
                        else (None if awaiting else "snapshot_missing")
                    ),
                    first_due_at=first_due,
                )
            ],
            now,
        )
    state = (
        alert_state
        if alert_state is not None
        else (alert_monitor.status() if hasattr(alert_monitor, "status") else {})
    )
    raw_states = state.get("tickerStates") if isinstance(state, dict) else {}
    ticker_states = raw_states if isinstance(raw_states, dict) else {}
    raw_quotes = state.get("quotes") if isinstance(state, dict) else {}
    quotes = raw_quotes if isinstance(raw_quotes, dict) else {}
    top_attempt = (
        parse_utc_timestamp(state.get("lastAttemptAt")) if isinstance(state, dict) else None
    )

    research = getattr(alert_monitor, "research", None)
    items_by_ticker: dict[str, Any] = {}
    if instruments is not None:
        for item in instruments:
            ticker = str(item.ticker).strip().upper()
            if ticker and bool(getattr(item, "held", False)) is held_only:
                items_by_ticker[ticker] = item
    elif research is not None and hasattr(research, "instruments"):
        try:
            for item in research.instruments(latest):
                ticker = str(item.ticker).strip().upper()
                if ticker and bool(getattr(item, "held", False)) is held_only:
                    items_by_ticker[ticker] = item
        except Exception:
            items_by_ticker = {}

    if not items_by_ticker and instruments is None:
        for ticker, ts in ticker_states.items():
            if isinstance(ts, dict) and bool(ts.get("held", False)) is held_only:
                items_by_ticker[str(ticker).upper()] = None

    if not items_by_ticker:
        return evaluate_source_freshness(spec, (), now)

    added_map = added_at_by_ticker or {}
    exchange_map = exchanges or {}
    lines: list[SourceLineObservation] = []
    for ticker in sorted(items_by_ticker):
        item = items_by_ticker[ticker]
        ts = ticker_states.get(ticker) if isinstance(ticker_states.get(ticker), dict) else {}
        quote = quotes.get(ticker) if isinstance(quotes.get(ticker), dict) else {}
        calendar = ts.get("calendar") or quote.get("calendar")
        if not calendar:
            calendar = _resolve_alert_item_calendar(ticker, item, research, latest, exchange_map)
        clock = (
            _clock_for(str(calendar), now, calendar_provider, clock_cache)
            if isinstance(calendar, str) and calendar
            else None
        )
        raw_reason = ts.get("reason")
        mapped_reason = _ALERT_REASON_MAP.get(raw_reason) if isinstance(raw_reason, str) else None
        if clock is None and mapped_reason is None:
            mapped_reason = "unknown_exchange"
        is_empty = mapped_reason == "empty_response"
        last_success = parse_utc_timestamp(ts.get("lastSuccessAt"))
        data_as_of = parse_utc_timestamp(ts.get("lastValidAsOf") or quote.get("asOf"))
        item_added = _valid_enrollment(
            parse_utc_timestamp(getattr(item, "added_at", None)) or added_map.get(ticker),
            now,
        )
        enrolled = _newest_timestamp(
            item_added,
            monitor_enabled_at if top_attempt is None else None,
        )
        ts_attempt = parse_utc_timestamp(ts.get("lastAttemptAt"))
        if ts_attempt is not None:
            last_attempt = ts_attempt
        elif top_attempt is not None and (enrolled is None or top_attempt >= enrolled):
            last_attempt = top_attempt
        else:
            last_attempt = None

        first_due: datetime | None = None
        if last_success is None and last_attempt is None and mapped_reason is None:
            first_due = _first_due_session(enrolled, interval_seconds, clock, now)
        awaiting = (
            last_success is None
            and last_attempt is None
            and mapped_reason is None
            and first_due is not None
            and now < first_due
        )
        lines.append(
            SourceLineObservation(
                key=ticker,
                public=False,
                calendar=str(calendar) if isinstance(calendar, str) and calendar else None,
                last_attempt_at=last_attempt,
                last_success_at=last_success,
                data_as_of=data_as_of,
                ever_succeeded=last_success is not None or data_as_of is not None,
                availability=(
                    "unknown"
                    if mapped_reason == "unknown_exchange" or awaiting
                    else (
                        "error"
                        if mapped_reason is not None
                        else ("available" if last_success is not None else "missing")
                    )
                ),
                empty_response=is_empty,
                error_reason=None if is_empty else mapped_reason,
                retries_exhausted=bool(ts.get("retriesExhausted", False)),
                market_clock=clock,
                require_current_session=True,
                first_due_at=first_due,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def _sector_error_reason(message: Any) -> FreshnessReasonCode | None:
    if not isinstance(message, str) or not message.strip():
        return None
    lowered = message.lower()
    if "rate" in lowered or "paused" in lowered:
        return "rate_limited"
    if "no prices" in lowered:
        return "empty_response"
    return "fetch_error"


def _eval_sector_boards(
    *,
    sector_monitor: Any,
    calendar_provider: SessionCalendarProvider,
    clock_cache: dict[str, MarketClockState | None],
    now: datetime,
) -> SourceFreshness:
    enabled = bool(
        sector_monitor is not None
        and getattr(sector_monitor, "available", False)
        and getattr(sector_monitor, "enabled", False)
    )
    interval = int(getattr(sector_monitor, "interval_seconds", 600)) if sector_monitor else 600
    spec = SourceFreshnessSpec(
        source_id="sector_boards",
        channel="sectors",
        tier="optional",
        enabled=enabled,
        schedule_kind="exchange_session",
        expected_interval_seconds=max(1, interval),
        market_hours_only=True,
    )
    if not enabled:
        return evaluate_source_freshness(spec, (), now)

    entries_fn = getattr(sector_monitor, "market_entries", None)
    if callable(entries_fn):
        market_entries = entries_fn()
    else:
        raw_state = getattr(sector_monitor, "_state", {})
        raw_markets = raw_state.get("markets") if isinstance(raw_state, dict) else {}
        market_entries = raw_markets if isinstance(raw_markets, dict) else {}
    monitor_enabled_at = _valid_enrollment(
        parse_utc_timestamp(getattr(sector_monitor, "enabled_at", None)), now
    )
    boards = getattr(sector_monitor, "boards", None)
    open_grace_seconds = int(OPEN_GRACE.total_seconds())
    lines: list[SourceLineObservation] = []
    for market, cfg in MARKETS.items():
        clock = _clock_for(cfg.calendar, now, calendar_provider, clock_cache)
        board = boards.load(market) if boards is not None else None
        entry = market_entries.get(market) if isinstance(market_entries.get(market), dict) else {}
        last_attempt = parse_utc_timestamp(entry.get("lastAttemptAt"))
        board_fetched = parse_utc_timestamp(getattr(board, "fetched_at", None))
        entry_success = parse_utc_timestamp(entry.get("lastSuccessAt"))
        last_success = _newest_timestamp(board_fetched, entry_success)
        data_as_of = parse_utc_timestamp(getattr(board, "as_of", None))
        err_reason = _sector_error_reason(entry.get("lastError"))
        is_empty = err_reason == "empty_response"
        market_interval = cfg.refresh_minutes * 60
        first_due: datetime | None = None
        if last_success is None and last_attempt is None and err_reason is None:
            first_due = _first_due_session(
                monitor_enabled_at,
                market_interval,
                clock,
                now,
                open_grace_seconds=open_grace_seconds,
            )
        awaiting = (
            last_success is None
            and last_attempt is None
            and err_reason is None
            and first_due is not None
            and now < first_due
        )
        lines.append(
            SourceLineObservation(
                key=market,
                public=True,
                calendar=cfg.calendar,
                expected_interval_seconds=market_interval,
                last_attempt_at=last_attempt,
                last_success_at=last_success,
                data_as_of=data_as_of,
                ever_succeeded=last_success is not None,
                availability=(
                    "error"
                    if err_reason is not None
                    else (
                        "available"
                        if last_success is not None
                        else ("unknown" if awaiting else "missing")
                    )
                ),
                empty_response=is_empty,
                error_reason=None if is_empty else err_reason,
                market_clock=clock,
                require_current_session=True,
                require_settled_session=True,
                settled_session_date=getattr(board, "session_date", None),
                settled_complete=bool(board is not None and getattr(board, "complete", False)),
                settle_after_seconds=int(COMPLETE_AFTER.total_seconds()),
                settle_window_seconds=int(GIVE_UP_AFTER.total_seconds()),
                open_grace_seconds=open_grace_seconds,
                first_due_at=first_due,
            )
        )
    return evaluate_source_freshness(spec, lines, now)


def evaluate_runtime_freshness(
    *,
    store: Any,
    latest: SnapshotManifest | None,
    settings: Any,
    intraday_scheduler: Any = None,
    performance_scheduler: Any = None,
    scheduler: Any = None,
    alert_monitor: Any = None,
    sector_monitor: Any = None,
    watchlist: Any = None,
    preferences: Any = None,
    broker_profiles: Iterable[str] | None = None,
    assistant_enabled: bool | None = None,
    macro_catalog: Sequence[CalendarSource] | None = None,
    calendar_provider: SessionCalendarProvider | None = None,
    now: datetime | None = None,
    redact_private: bool = False,
) -> DataFreshnessReport:
    """Evaluate every backend source's freshness independently of manifest age."""

    utc_now = (now or datetime.now(UTC)).astimezone(UTC)
    refs = {artifact.key: artifact for artifact in latest.artifacts} if latest is not None else {}

    live_enabled = bool(
        getattr(intraday_scheduler, "enabled", getattr(settings, "intraday_enabled", False))
    )
    live_interval = int(
        getattr(
            intraday_scheduler,
            "interval_seconds",
            getattr(settings, "intraday_interval_seconds", 600),
        )
    )
    live_tz = str(
        getattr(
            intraday_scheduler,
            "timezone_name",
            getattr(settings, "intraday_timezone", "Europe/London"),
        )
    )
    if intraday_scheduler is not None and hasattr(intraday_scheduler, "window_label"):
        live_start, live_end = intraday_scheduler.window_label
    else:
        live_start = str(getattr(settings, "intraday_window_start", "00:00"))
        live_end = str(getattr(settings, "intraday_window_end", "00:00"))
    live_weekdays = list(
        getattr(
            intraday_scheduler,
            "weekdays",
            getattr(settings, "intraday_weekdays", (1, 2, 3, 4, 5, 6, 7)),
        )
    )

    perf_enabled = bool(
        getattr(
            performance_scheduler,
            "enabled",
            bool(getattr(settings, "performance_enabled", False)),
        )
    )
    perf_interval = int(
        getattr(
            performance_scheduler,
            "interval_seconds",
            getattr(settings, "performance_interval_seconds", 1800),
        )
    )
    perf_tz = str(
        getattr(
            performance_scheduler,
            "timezone_name",
            getattr(settings, "intraday_timezone", "Europe/London"),
        )
    )
    if performance_scheduler is not None and hasattr(performance_scheduler, "window_label"):
        perf_start, perf_end = performance_scheduler.window_label
    else:
        perf_start, perf_end = "00:00", "00:00"
    perf_weekdays = list(getattr(performance_scheduler, "weekdays", (1, 2, 3, 4, 5, 6, 7)))

    research_enabled = bool(
        getattr(
            scheduler,
            "enabled",
            bool(
                getattr(settings, "research_enabled", None)
                if getattr(settings, "research_enabled", None) is not None
                else getattr(settings, "nightly_enabled", False)
            ),
        )
    )
    research_tz = str(
        getattr(scheduler, "timezone_name", getattr(settings, "nightly_timezone", "Europe/London"))
    )
    research_times = list(
        getattr(
            scheduler,
            "local_times",
            getattr(settings, "full_refresh_times", ("06:30", "12:00", "17:30", "22:30")),
        )
    )
    reconciliation_time_obj = getattr(scheduler, "reconciliation_time", None)
    reconciliation_time = (
        reconciliation_time_obj.strftime("%H:%M")
        if reconciliation_time_obj is not None
        else str(getattr(settings, "daily_reconciliation_time", research_times[-1]))
    )

    alerts_enabled = bool(alert_monitor is not None and getattr(alert_monitor, "enabled", False))
    sectors_enabled = bool(
        sector_monitor is not None
        and getattr(sector_monitor, "available", False)
        and getattr(sector_monitor, "enabled", False)
    )
    any_broker_enabled = live_enabled or perf_enabled or research_enabled
    any_enabled = any_broker_enabled or alerts_enabled or sectors_enabled

    if any_enabled:
        automation_updated, profile_enrolled_at, pref_assistant = _read_preferences_metadata(
            preferences
        )
    else:
        automation_updated, profile_enrolled_at, pref_assistant = None, {}, None

    effective_assistant = (
        assistant_enabled if assistant_enabled is not None else bool(pref_assistant)
    )
    live_enabled_at = automation_updated or parse_utc_timestamp(
        getattr(intraday_scheduler, "enabled_at", None)
    )
    perf_enabled_at = automation_updated or parse_utc_timestamp(
        getattr(performance_scheduler, "enabled_at", None)
    )
    research_enabled_at = automation_updated or parse_utc_timestamp(
        getattr(scheduler, "enabled_at", None)
    )

    profiles = _resolve_profiles(store, latest, refs, broker_profiles) if any_broker_enabled else ()
    if research_enabled or alerts_enabled:
        watchlist_items, watchlist_known = _watchlist_snapshot(watchlist)
        watchlist_tickers, added_at_by_ticker = _watchlist_metadata(watchlist_items)
    else:
        watchlist_items, watchlist_known = [], False
        watchlist_tickers, added_at_by_ticker = [], {}

    market_payload: dict[str, Any] | None = None
    if research_enabled and latest is not None and "research/market_snapshot.json" in refs:
        loaded_market, market_bad = _read_cached_json(
            store, latest, refs.get("research/market_snapshot.json")
        )
        if not market_bad and isinstance(loaded_market, dict):
            market_payload = loaded_market

    if research_enabled:
        store_root = getattr(store, "data_root", None)
        scheduled_universe = load_scheduled_research_universe(
            watchlist_tickers=watchlist_tickers,
            profiles=profiles,
            read_artifact=(
                (lambda key: _read_cached_json(store, latest, refs.get(key)))
                if latest is not None
                else (lambda _key: (None, False))
            ),
            has_snapshot=latest is not None,
            data_root=store_root if isinstance(store_root, Path) else None,
            include_direct_holdings=True,
        )
        expected_tickers = sorted(scheduled_universe.tickers)
        research_broker_known = scheduled_universe.broker_known
        non_equities, listings = _non_equity_tickers(
            store, latest, refs, market_payload, expected_tickers
        )
        non_equities.update(scheduled_universe.held_funds)
        market_tickers = _market_tickers(
            expected_tickers,
            watchlist_tickers,
            scheduled_universe.effective_broker,
            listings,
            market_payload,
        )
        if watchlist_known:
            expected_fundamentals = [t for t in expected_tickers if t not in non_equities]
            fundamentals_universe_known = True
        elif isinstance(market_payload, dict) and isinstance(
            market_payload.get("equity_tickers"), list
        ):
            fund_listings = market_payload.get("fund_listings")
            raw_tickers = market_payload.get("tickers")
            eq_list = sorted(
                {str(t).strip().upper() for t in market_payload["equity_tickers"] if str(t).strip()}
                | {t for t in expected_tickers if t not in non_equities}
            )
            tk_set = (
                {str(t).strip().upper() for t in raw_tickers if str(t).strip()}
                if isinstance(raw_tickers, list)
                else set(eq_list)
            )
            fl_set = (
                {str(k).strip().upper() for k in fund_listings if str(k).strip()}
                if isinstance(fund_listings, dict)
                else set()
            )
            if not isinstance(fund_listings, dict) or (set(eq_list) | fl_set) >= tk_set:
                expected_fundamentals = eq_list
                fundamentals_universe_known = True
            else:
                expected_fundamentals = [t for t in expected_tickers if t not in non_equities]
                fundamentals_universe_known = False
        else:
            expected_fundamentals = [t for t in expected_tickers if t not in non_equities]
            fundamentals_universe_known = False
    else:
        expected_tickers = []
        market_tickers = []
        research_broker_known = False
        non_equities = set()
        expected_fundamentals = []
        fundamentals_universe_known = False

    provider: SessionCalendarProvider = (
        calendar_provider
        or getattr(alert_monitor, "calendar_provider", None)
        or (ApiSessionCalendarProvider() if (alerts_enabled or sectors_enabled) else None)  # type: ignore[assignment]
    )
    clock_cache: dict[str, MarketClockState | None] = {}

    if alerts_enabled and latest is not None:
        alert_instruments, alert_exchanges = _load_alert_instruments_once(
            alert_monitor=alert_monitor,
            store=store,
            latest=latest,
            refs=refs,
            watchlist_items=watchlist_items,
            watchlist_known=watchlist_known,
        )
        alert_state = alert_monitor.status() if hasattr(alert_monitor, "status") else {}
    else:
        alert_instruments, alert_exchanges, alert_state = None, {}, None

    news_indices = _provider_news_indices() if (research_enabled and effective_assistant) else ()

    sources = [
        _eval_broker_live(
            store=store,
            latest=latest,
            refs=refs,
            profiles=profiles,
            enabled=live_enabled,
            interval_seconds=live_interval,
            timezone=live_tz,
            window_start=live_start,
            window_end=live_end,
            weekdays=live_weekdays,
            now=utc_now,
            source_enabled_at=live_enabled_at,
            profile_enrolled_at=profile_enrolled_at,
            scheduler=intraday_scheduler,
        ),
        _eval_broker_reconciliation(
            store=store,
            latest=latest,
            refs=refs,
            profiles=profiles,
            enabled=research_enabled,
            timezone=research_tz,
            reconciliation_time=reconciliation_time,
            now=utc_now,
            source_enabled_at=research_enabled_at,
            profile_enrolled_at=profile_enrolled_at,
            scheduler=scheduler,
        ),
        _eval_performance(
            store=store,
            latest=latest,
            refs=refs,
            profiles=profiles,
            enabled=perf_enabled,
            interval_seconds=perf_interval,
            timezone=perf_tz,
            window_start=perf_start,
            window_end=perf_end,
            weekdays=perf_weekdays,
            now=utc_now,
            source_enabled_at=perf_enabled_at,
            profile_enrolled_at=profile_enrolled_at,
            scheduler=performance_scheduler,
        ),
        _eval_alert_quotes(
            alert_monitor=alert_monitor,
            latest=latest,
            held_only=True,
            calendar_provider=provider,
            clock_cache=clock_cache,
            now=utc_now,
            instruments=alert_instruments,
            exchanges=alert_exchanges,
            alert_state=alert_state,
            added_at_by_ticker=added_at_by_ticker,
        ),
        _eval_alert_quotes(
            alert_monitor=alert_monitor,
            latest=latest,
            held_only=False,
            calendar_provider=provider,
            clock_cache=clock_cache,
            now=utc_now,
            instruments=alert_instruments,
            exchanges=alert_exchanges,
            alert_state=alert_state,
            added_at_by_ticker=added_at_by_ticker,
        ),
        _eval_research_dataset(
            source_id="research_market",
            tier="core",
            artifact_key="research/market_snapshot.json",
            coverage_name="technical",
            nested_section="technical",
            store=store,
            latest=latest,
            refs=refs,
            expected_tickers=market_tickers,
            enabled=research_enabled,
            timezone=research_tz,
            local_times=research_times,
            now=utc_now,
            universe_known=watchlist_known,
            added_at_by_ticker=added_at_by_ticker,
            source_enabled_at=research_enabled_at,
            scheduler=scheduler,
        ),
        _eval_research_dataset(
            source_id="research_technical",
            tier="optional",
            artifact_key="research/technical.json",
            coverage_name="technical",
            nested_section=None,
            store=store,
            latest=latest,
            refs=refs,
            expected_tickers=market_tickers,
            enabled=research_enabled,
            timezone=research_tz,
            local_times=research_times,
            now=utc_now,
            universe_known=watchlist_known,
            added_at_by_ticker=added_at_by_ticker,
            source_enabled_at=research_enabled_at,
            scheduler=scheduler,
        ),
        _eval_research_dataset(
            source_id="research_fundamentals",
            tier="optional",
            artifact_key="research/fundamentals.json",
            coverage_name="fundamentals",
            nested_section=None,
            store=store,
            latest=latest,
            refs=refs,
            expected_tickers=expected_fundamentals,
            enabled=research_enabled,
            timezone=research_tz,
            local_times=research_times,
            now=utc_now,
            universe_known=fundamentals_universe_known,
            excluded_tickers=non_equities,
            added_at_by_ticker=added_at_by_ticker,
            source_enabled_at=research_enabled_at,
            scheduler=scheduler,
        ),
        _eval_research_news(
            store=store,
            latest=latest,
            refs=refs,
            expected_tickers=expected_tickers,
            enabled=research_enabled,
            timezone=research_tz,
            local_times=research_times,
            now=utc_now,
            universe_known=watchlist_known,
            broker_known=research_broker_known,
            expected_indices=news_indices,
            added_at_by_ticker=added_at_by_ticker,
            source_enabled_at=research_enabled_at,
            scheduler=scheduler,
        ),
        _eval_macro_calendar(
            store=store,
            latest=latest,
            refs=refs,
            enabled=research_enabled,
            timezone=research_tz,
            local_times=research_times,
            now=utc_now,
            macro_catalog=macro_catalog,
            source_enabled_at=research_enabled_at,
            scheduler=scheduler,
        ),
        _eval_sector_boards(
            sector_monitor=sector_monitor,
            calendar_provider=provider,
            clock_cache=clock_cache,
            now=utc_now,
        ),
    ]
    report = build_freshness_report(
        sources,
        now=utc_now,
        snapshot_run_id=latest.run_id if latest is not None else None,
        snapshot_created_at=latest.created_at if latest is not None else None,
    )
    return report.redacted() if redact_private else report


__all__ = ["NEWS_CACHE_INTERVAL_SECONDS", "evaluate_runtime_freshness"]
