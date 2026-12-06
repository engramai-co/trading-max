"""Refresh lightweight market data and derive active portfolio alerts."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import os
import threading
import weakref
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

import yfinance as yf
from trading_max.domain.freshness import (
    ExchangeSessionWindow,
    FreshnessReasonCode,
    MarketClockState,
    SessionCalendarProvider,
    classify_market_clock,
    parse_utc_timestamp,
)
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError
from trading_max.reference.quote_units import major_quote_unit
from trading_max.research.calendar import (
    DefaultSessionCalendarProvider,
    exchange_calendar_bounds,
    exchange_session_windows,
)
from trading_max.research.venues import (
    VenueResolution,
    resolve_venue,
    row_claims,
    watchlist_claims,
    yahoo_venue_metadata,
)

from .india_sessions import INDIA_END, INDIA_START, INDIAN_EXCHANGES, india_sessions
from .models import ResearchAlert, SnapshotManifest
from .sector_sessions import MARKETS, XSHG_END, XSHG_START, exchange_sessions

if TYPE_CHECKING:
    from .artifacts import ArtifactStore
    from .research import ResearchLedger


JsonObject = dict[str, Any]
MergeAlertEvaluator = Callable[
    [str, dict[str, tuple[JsonObject, JsonObject]], JsonObject, datetime],
    dict[str, dict[str, JsonObject] | None] | None,
]

DEFAULT_MAX_RETRIES = 2
DEFAULT_MIN_QUOTE_MAX_AGE_SECONDS = 1800
DEFAULT_FUTURE_SKEW_SECONDS = 60

_TIMEZONES_BY_CALENDAR = {cfg.calendar: cfg.timezone for cfg in MARKETS.values()}
_TIMEZONES_BY_CALENDAR.update(
    {
        "XBOM": "Asia/Kolkata",
        "ROCO": "Asia/Taipei",
        "XSHG": "Asia/Shanghai",
        "XSES": "Asia/Singapore",
    }
)
_EXTRA_CALENDARS_BY_MIC: dict[str, str] = {
    "XNSE": "XNSE",
    "XBOM": "XBOM",
    "ROCO": "ROCO",
    "XSHG": "XSHG",
    "XSHE": "XSHG",
    "XSES": "XSES",
    "XJSE": "XJSE",
    "BVMF": "BVMF",
    "XMEX": "XMEX",
    "XTSX": "XTSX",
    "XOSE": "XTKS",
    "BATY": "XNYS",
}
LOGGER = logging.getLogger(__name__)
_ARTIFACT_PIN_ERRORS = (
    ArtifactIntegrityError,
    SnapshotIntegrityError,
    OSError,
    EOFError,
    RecursionError,
    zlib.error,
)
_NON_RETRYABLE_REASONS = frozenset(
    {"market_closed", "venue_conflict", "unknown_exchange", "artifact_unreadable"}
)
_STALE_REASONS = frozenset({"stale_quote", "wrong_session_quote", "regressed_quote"})
_LIVE_PRICE_ALERT_TYPES = frozenset({"position", "options"})


class _PathLock:
    """Weak-referenceable shared reentrant lock for a single ``alert-monitor.json`` path."""

    __slots__ = ("__weakref__", "flock_depth", "lock")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.flock_depth = 0


_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: weakref.WeakValueDictionary[Path, _PathLock] = weakref.WeakValueDictionary()


def _shared_path_lock(path: Path) -> _PathLock:
    resolved = path.expanduser().resolve()
    with _STORE_LOCKS_GUARD:
        entry = _STORE_LOCKS.get(resolved)
        if entry is None:
            entry = _PathLock()
            _STORE_LOCKS[resolved] = entry
        return entry


def resolve_session_calendar(resolution: VenueResolution) -> str | None:
    """Map a resolved listing venue (including API-verified MICs) to a session calendar."""

    if resolution.conflict:
        return None
    if resolution.calendar:
        return resolution.calendar
    mic = resolution.mic
    if mic is not None:
        return _EXTRA_CALENDARS_BY_MIC.get(mic)
    return None


def classify_session_clock(
    calendar: str | None,
    now: datetime,
    provider: SessionCalendarProvider,
    cache: dict[str, MarketClockState | None] | None = None,
) -> MarketClockState | None:
    """Resolve an exchange clock, returning ``None`` when no verified schedule covers ``now``."""

    if not calendar:
        return None
    if cache is not None and calendar in cache:
        return cache[calendar]
    clock = classify_market_clock(calendar, now, provider)
    result = clock if clock.coverage_known else None
    if cache is not None:
        cache[calendar] = result
    return result


class ApiSessionCalendarProvider:
    """Exchange-calendar provider incorporating API-specific India/Taiwan/Shanghai rules."""

    def __init__(self) -> None:
        self._fallback = DefaultSessionCalendarProvider()

    def coverage_bounds(self, calendar: str) -> tuple[date | None, date | None] | None:
        if calendar in INDIAN_EXCHANGES:
            return (INDIA_START, INDIA_END)
        if calendar == "XSHG":
            return (XSHG_START, XSHG_END)
        if calendar == "ROCO":
            return exchange_calendar_bounds("XTAI")
        return self._fallback.coverage_bounds(calendar)

    def sessions(
        self,
        calendar: str,
        start: date,
        end: date,
    ) -> tuple[ExchangeSessionWindow, ...]:
        if calendar in INDIAN_EXCHANGES:
            q_start = max(start, INDIA_START)
            q_end = min(end, INDIA_END)
            if q_start > q_end:
                return ()
            return tuple(
                ExchangeSessionWindow(
                    calendar=calendar,
                    session_date=window.date,
                    open_at=window.open,
                    close_at=window.close,
                    break_start=window.break_start,
                    break_end=window.break_end,
                    early_close=False,
                )
                for window in india_sessions(calendar, q_start, q_end)
            )
        if calendar in {"XTAI", "ROCO", "XSHG"}:
            q_start, q_end = start, end
            if calendar == "XSHG":
                q_start = max(start, XSHG_START)
                q_end = min(end, XSHG_END)
                if q_start > q_end:
                    return ()
            return tuple(
                ExchangeSessionWindow(
                    calendar=calendar,
                    session_date=window.date,
                    open_at=window.open,
                    close_at=window.close,
                    break_start=window.break_start,
                    break_end=window.break_end,
                    early_close=False,
                )
                for window in exchange_sessions(calendar, q_start, q_end)
            )
        return exchange_session_windows(calendar, start, end)

    def timezone(self, calendar: str) -> str | None:
        if calendar in _TIMEZONES_BY_CALENDAR:
            return _TIMEZONES_BY_CALENDAR[calendar]
        return self._fallback.timezone(calendar)


class QuoteProvider(Protocol):
    def fetch(self, tickers: Iterable[str]) -> dict[str, JsonObject]: ...


class YFinanceQuoteProvider:
    """Read the unit and symbol from the chart response containing each mark."""

    def fetch(self, tickers: Iterable[str]) -> dict[str, JsonObject]:
        quotes = {}
        for ticker in sorted({ticker.strip().upper() for ticker in tickers if ticker}):
            try:
                instrument = yf.Ticker(ticker)
                frame = instrument.history(
                    period="1d", interval="5m", auto_adjust=False, timeout=10
                )
                if frame.empty:
                    continue
                # get_history_metadata() may issue another chart request.
                history = getattr(instrument, "_price_history", None)
                metadata = getattr(history, "_history_metadata", None) or {}
                closes = frame["Close"].dropna()
                if closes.empty or not metadata.get("currency") or not metadata.get("symbol"):
                    continue
                price = float(closes.iloc[-1])
                if math.isfinite(price) and price > 0:
                    quotes[ticker] = {
                        "price": price,
                        "asOf": closes.index[-1].isoformat(),
                        "currency": metadata["currency"],
                        "provider_venue": yahoo_venue_metadata(metadata),
                    }
            except (OSError, ValueError, KeyError, RuntimeError):
                continue
        return quotes


def convert_quote_row(
    ticker: str,
    row: Any,
    *,
    pinned: Any,
    unit: str,
) -> tuple[float, str] | None:
    """Validate venue compatibility and convert a quote row into ``unit``."""

    if not isinstance(row, dict):
        return None
    price = row.get("price")
    as_of = row.get("asOf")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not isinstance(as_of, str):
        return None
    currency = row.get("currency")
    if not isinstance(currency, str) or not currency or not unit:
        return None
    if pinned.venue(*row_claims(ticker, row)).conflict or not math.isfinite(price) or price <= 0:
        return None
    major, divisor = major_quote_unit(currency)
    target, multiplier = major_quote_unit(unit)
    if major != target:
        return None
    return price / divisor * multiplier, as_of


_convert_quote_row = convert_quote_row


def _max_iso_timestamp(first: Any, second: Any) -> Any:
    first_dt = parse_utc_timestamp(first)
    second_dt = parse_utc_timestamp(second)
    if first_dt is None:
        return second
    if second_dt is None:
        return first
    return first if first_dt >= second_dt else second


def _row_is_newer_attempt(existing_ts: Any, candidate_ts: Any) -> bool:
    if not isinstance(existing_ts, dict) or not isinstance(candidate_ts, dict):
        return False
    existing_started = parse_utc_timestamp(existing_ts.get("cycleStartedAt"))
    candidate_started = parse_utc_timestamp(candidate_ts.get("cycleStartedAt"))
    if (
        existing_started is not None
        and candidate_started is not None
        and existing_started != candidate_started
    ):
        return existing_started > candidate_started
    existing_attempt = parse_utc_timestamp(existing_ts.get("lastAttemptAt"))
    candidate_attempt = parse_utc_timestamp(candidate_ts.get("lastAttemptAt"))
    if (
        existing_attempt is not None
        and candidate_attempt is not None
        and existing_attempt != candidate_attempt
    ):
        return existing_attempt > candidate_attempt
    return False


def _valid_quote_as_of(ts: Any, quote: Any) -> datetime | None:
    quote_as_of = parse_utc_timestamp(quote.get("asOf")) if isinstance(quote, dict) else None
    state_as_of = parse_utc_timestamp(ts.get("lastValidAsOf")) if isinstance(ts, dict) else None
    if quote_as_of is not None and state_as_of is not None:
        return quote_as_of if quote_as_of >= state_as_of else state_as_of
    return quote_as_of or state_as_of


def _sync_last_valid_fields(
    target: dict[str, Any],
    quote_ts: dict[str, Any],
    quote_row: dict[str, Any] | None,
) -> None:
    if quote_ts.get("lastSuccessAt") is not None:
        target["lastSuccessAt"] = quote_ts["lastSuccessAt"]
    elif isinstance(quote_row, dict) and quote_row.get("asOf") is not None:
        target["lastSuccessAt"] = quote_row["asOf"]
    else:
        target.pop("lastSuccessAt", None)
    for field, quote_key in (
        ("lastValidPrice", "price"),
        ("lastValidAsOf", "asOf"),
        ("lastValidCurrency", "currency"),
        ("lastValidSessionDate", "sessionDate"),
    ):
        if quote_ts.get(field) is not None:
            target[field] = quote_ts[field]
        elif isinstance(quote_row, dict) and quote_row.get(quote_key) is not None:
            target[field] = quote_row[quote_key]


def _merge_ticker_row(
    ex_ts: dict[str, Any],
    ex_quote: Any,
    cand_ts: dict[str, Any],
    cand_quote: Any,
    *,
    same_snapshot: bool,
    default_max_age: int,
) -> tuple[dict[str, Any], dict[str, Any] | None, str, str, bool, bool]:
    """Merge attempt order and valid quote observation time independently.

    Returns ``(state, quote, live_alert_src, non_live_alert_src, split_merged, cand_quote_fresh)``.
    """

    ex_newer_attempt = _row_is_newer_attempt(ex_ts, cand_ts)
    ex_as_of = _valid_quote_as_of(ex_ts, ex_quote)
    cand_as_of = _valid_quote_as_of(cand_ts, cand_quote)
    ex_quote_dict = dict(ex_quote) if isinstance(ex_quote, dict) else None
    cand_quote_dict = dict(cand_quote) if isinstance(cand_quote, dict) else None

    if ex_newer_attempt:
        cand_has_newer_quote = cand_as_of is not None and (
            ex_as_of is None or cand_as_of > ex_as_of
        )
        if not cand_has_newer_quote:
            return dict(ex_ts), ex_quote_dict, "existing", "existing", False, False
        attempt_side, quote_side = "existing", "candidate"
        attempt_ts, quote_ts = ex_ts, cand_ts
        quote_row, quote_as_of = cand_quote_dict, cand_as_of
    else:
        ex_has_newer_quote = ex_as_of is not None and (cand_as_of is None or ex_as_of > cand_as_of)
        if not ex_has_newer_quote:
            return (
                dict(cand_ts),
                cand_quote_dict,
                "candidate",
                "candidate",
                False,
                cand_ts.get("status") == "fresh",
            )
        attempt_side, quote_side = "candidate", "existing"
        attempt_ts, quote_ts = cand_ts, ex_ts
        quote_row, quote_as_of = ex_quote_dict, ex_as_of

    # Split winner: preserve the newer cycle/attempt ordering without rolling back
    # the newer valid quote observation (and keep lastValid* + live alerts consistent).
    merged_quote = dict(quote_row) if isinstance(quote_row, dict) else None
    attempt_status = attempt_ts.get("status")
    quote_attempt_dt = parse_utc_timestamp(quote_ts.get("lastAttemptAt"))
    attempt_dt = parse_utc_timestamp(attempt_ts.get("lastAttemptAt"))
    latest_attempt_dt = (
        quote_attempt_dt
        if attempt_dt is None
        else (attempt_dt if quote_attempt_dt is None else max(quote_attempt_dt, attempt_dt))
    )
    row_max_age = merged_quote.get("maxAgeSeconds") if merged_quote is not None else None
    max_age = (
        row_max_age
        if isinstance(row_max_age, int) and not isinstance(row_max_age, bool) and row_max_age > 0
        else default_max_age
    )
    expired = (
        latest_attempt_dt is not None
        and quote_as_of is not None
        and (latest_attempt_dt - quote_as_of).total_seconds() > max_age
    )
    attempt_session = attempt_ts.get("sessionDate")
    quote_session = (
        merged_quote.get("sessionDate") if merged_quote is not None else None
    ) or quote_ts.get("lastValidSessionDate")
    same_session = not (
        isinstance(attempt_session, str)
        and attempt_session
        and isinstance(quote_session, str)
        and quote_session
        and attempt_session != quote_session
    )
    quote_valid_live = (
        merged_quote is not None
        and merged_quote.get("validForAlerts") is True
        and merged_quote.get("currentSession") is True
        and not expired
        and same_session
    )
    quote_finished_after_failure = (
        attempt_status in {"stale", "never_succeeded", "unknown"}
        and quote_attempt_dt is not None
        and attempt_dt is not None
        and quote_attempt_dt > attempt_dt
    )

    if quote_valid_live and (attempt_status == "fresh" or quote_finished_after_failure):
        merged_state = dict(quote_ts)
        _sync_last_valid_fields(merged_state, quote_ts, merged_quote)
        if "held" in attempt_ts:
            merged_state["held"] = attempt_ts["held"]
        for ts_field in ("cycleStartedAt", "lastAttemptAt", "nextAttemptAt"):
            best = _max_iso_timestamp(ex_ts.get(ts_field), cand_ts.get(ts_field))
            if best is not None:
                merged_state[ts_field] = best
        if attempt_ts.get("lastAttemptSessionDate") is not None:
            merged_state["lastAttemptSessionDate"] = attempt_ts["lastAttemptSessionDate"]
        non_live_src = quote_side if same_snapshot else attempt_side
        if not same_snapshot:
            merged_state.pop("alertEvalKey", None)
        return (
            merged_state,
            merged_quote,
            quote_side,
            non_live_src,
            True,
            quote_side == "candidate",
        )

    if merged_quote is not None:
        merged_quote["validForAlerts"] = False
        merged_quote["currentSession"] = False
    merged_state = dict(attempt_ts)
    if attempt_status == "fresh":
        if (
            quote_ts.get("status") == "closed"
            and quote_attempt_dt is not None
            and (attempt_dt is None or quote_attempt_dt >= attempt_dt)
        ):
            merged_state["status"] = "closed"
            merged_state["reason"] = quote_ts.get("reason")
            merged_state["marketOpen"] = False
        else:
            merged_state["status"] = "stale"
            merged_state["reason"] = "regressed_quote" if expired else quote_ts.get("reason")
    elif attempt_status == "never_succeeded":
        merged_state["status"] = "stale"
    _sync_last_valid_fields(merged_state, quote_ts, merged_quote)
    for ts_field in ("cycleStartedAt", "lastAttemptAt", "nextAttemptAt"):
        best = _max_iso_timestamp(ex_ts.get(ts_field), cand_ts.get(ts_field))
        if best is not None:
            merged_state[ts_field] = best
    merged_state.pop("alertEvalKey", None)
    return merged_state, merged_quote, "none", attempt_side, True, False


def _serialize_alert_items(
    alerts: list[ResearchAlert],
    previous: JsonObject,
    now_iso: str,
) -> dict[str, JsonObject]:
    active: dict[str, JsonObject] = {}
    for alert in alerts:
        old = previous.get(alert.alert_id)
        first_seen = (
            old.get("firstSeenAt") if isinstance(old, dict) and old.get("firstSeenAt") else now_iso
        )
        active[alert.alert_id] = {
            **alert.model_dump(mode="json", by_alias=True),
            "firstSeenAt": first_seen,
            "lastSeenAt": now_iso,
        }
    return active


class _ReadOnlyWatchlist:
    """Read-only adapter so direct merge_save re-evaluation never writes watchlist state."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def listing_exchanges(self) -> Any:
        return self._inner.listing_exchanges()

    def items(self) -> list[Any]:
        return list(self._inner.peek_items())

    def categories(self) -> list[Any]:
        return []


class LiveAlertStore:
    """Small persistent cache shared by the monitor and request handlers."""

    def __init__(
        self,
        data_root: Path,
        *,
        now: Callable[[], datetime] | None = None,
        calendar_provider: SessionCalendarProvider | None = None,
        default_max_age_seconds: int = DEFAULT_MIN_QUOTE_MAX_AGE_SECONDS,
        alert_evaluator: MergeAlertEvaluator | None = None,
    ) -> None:
        self._data_root = data_root
        self.path = data_root / "state" / "alert-monitor.json"
        self._lock_ref = _shared_path_lock(self.path)
        self._lock = self._lock_ref.lock
        self._now = now or (lambda: datetime.now(UTC))
        self._calendar_provider = calendar_provider
        self._default_max_age_seconds = max(1, int(default_max_age_seconds))
        self._alert_evaluator = alert_evaluator

    @contextmanager
    def _commit_lock(self) -> Iterator[None]:
        """Serialize commits across LiveAlertStore instances and OS processes."""

        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd: int | None = None
            if fcntl is not None and self._lock_ref.flock_depth == 0:
                lock_path = self.path.with_name(f"{self.path.name}.lock")
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(lock_fd)
                    raise
            self._lock_ref.flock_depth += 1
            try:
                yield
            finally:
                self._lock_ref.flock_depth -= 1
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(lock_fd)

    def load(self) -> JsonObject:
        with self._lock:
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, ValueError):
                return {"schemaVersion": 2, "quotes": {}, "alerts": {}, "tickerStates": {}}
            return payload if isinstance(payload, dict) else {}

    def revision(self) -> str:
        """Return a cheap cache key without decoding the alert payload."""

        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return "missing"
        return f"{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}"

    def save(self, payload: JsonObject) -> None:
        with self._commit_lock():
            temporary = self.path.with_name(
                f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.path)

    def _default_reevaluate_alerts(
        self,
        snapshot_run_id: str,
        ticker_inputs: dict[str, tuple[JsonObject, JsonObject]],
        previous_alerts: JsonObject,
        eval_now: datetime,
    ) -> dict[str, dict[str, JsonObject] | None] | None:
        if (
            not snapshot_run_id
            or Path(snapshot_run_id).name != snapshot_run_id
            or snapshot_run_id in {".", ".."}
        ):
            return None
        manifest_path = self._data_root / "snapshots" / snapshot_run_id / "manifest.json"
        if not manifest_path.is_file():
            return None
        try:
            from .artifacts import ArtifactStore
            from .research import ResearchLedger
            from .watchlist import WatchlistStore

            store = ArtifactStore(self._data_root)
            manifest = store.load_manifest(snapshot_run_id)
            watchlist = _ReadOnlyWatchlist(WatchlistStore(self._data_root))
            ledger = ResearchLedger(store, watchlist, None)  # type: ignore[arg-type]
        except Exception:
            LOGGER.warning(
                "live alert store could not load snapshot for cross-snapshot alert re-evaluation",
                exc_info=True,
            )
            return None

        provider = self._calendar_provider or ApiSessionCalendarProvider()
        clock_cache: dict[tuple[str | None, datetime], MarketClockState | None] = {}
        results: dict[str, dict[str, JsonObject] | None] = {}
        for ticker, (quote_row, row_state) in ticker_inputs.items():
            ticker_now = parse_utc_timestamp(row_state.get("lastAttemptAt")) or eval_now
            observed_at = parse_utc_timestamp(quote_row.get("asOf"))
            if observed_at is None:
                results[ticker] = {}
                continue
            if (observed_at - ticker_now).total_seconds() > DEFAULT_FUTURE_SKEW_SECONDS:
                results[ticker] = {}
                continue
            row_max_age = quote_row.get("maxAgeSeconds")
            max_age = (
                row_max_age
                if isinstance(row_max_age, int)
                and not isinstance(row_max_age, bool)
                and row_max_age > 0
                else self._default_max_age_seconds
            )
            if (ticker_now - observed_at).total_seconds() > max_age:
                results[ticker] = {}
                continue
            cal_name = quote_row.get("calendar") or row_state.get("calendar")
            cal_str = cal_name if isinstance(cal_name, str) and cal_name else None
            c_key = (cal_str, ticker_now)
            if c_key not in clock_cache:
                clock_cache[c_key] = classify_session_clock(cal_str, ticker_now, provider)
            clock = clock_cache[c_key]
            if (
                clock is None
                or not clock.is_open
                or clock.current_session is None
                or not clock.current_session.contains_observation(observed_at)
            ):
                results[ticker] = {}
                continue
            try:
                alerts = ledger.alerts(
                    ticker,
                    manifest,
                    live_quote_row=quote_row,
                    require_live_price=True,
                    now=ticker_now,
                    calendar_provider=provider,
                )
            except Exception:
                results[ticker] = None
                continue
            live_only = [item for item in alerts if item.alert_type in _LIVE_PRICE_ALERT_TYPES]
            results[ticker] = _serialize_alert_items(
                live_only, previous_alerts, ticker_now.isoformat()
            )
        return results

    def merge_save(
        self,
        candidate: JsonObject,
        *,
        alert_evaluator: MergeAlertEvaluator | None = None,
    ) -> JsonObject:
        """Atomically persist ``candidate`` without rolling back newer concurrent cycles or rows."""

        with self._commit_lock():
            existing = self.load()
            merged = dict(candidate)
            existing_states = (
                existing.get("tickerStates")
                if isinstance(existing.get("tickerStates"), dict)
                else {}
            )
            existing_quotes = (
                existing.get("quotes") if isinstance(existing.get("quotes"), dict) else {}
            )
            existing_alerts = (
                existing.get("alerts") if isinstance(existing.get("alerts"), dict) else {}
            )
            cand_states = (
                dict(candidate["tickerStates"])
                if isinstance(candidate.get("tickerStates"), dict)
                else {}
            )
            cand_quotes = (
                dict(candidate["quotes"]) if isinstance(candidate.get("quotes"), dict) else {}
            )
            cand_alerts = (
                dict(candidate["alerts"]) if isinstance(candidate.get("alerts"), dict) else {}
            )

            ex_started = parse_utc_timestamp(existing.get("cycleStartedAt"))
            cand_started = parse_utc_timestamp(candidate.get("cycleStartedAt"))
            ex_attempt = parse_utc_timestamp(existing.get("lastAttemptAt"))
            cand_attempt = parse_utc_timestamp(candidate.get("lastAttemptAt"))
            existing_has_snapshot = existing.get("phase") != "waiting-for-snapshot" and (
                bool(existing.get("snapshotRunId")) or bool(existing_states)
            )
            candidate_waiting = candidate.get("phase") == "waiting-for-snapshot"
            existing_is_newer_cycle = (
                ex_started is not None and (cand_started is None or ex_started > cand_started)
            ) or (
                ex_started is not None
                and cand_started is not None
                and ex_started == cand_started
                and ex_attempt is not None
                and (cand_attempt is None or ex_attempt > cand_attempt)
            )

            if existing_is_newer_cycle and candidate_waiting and existing_has_snapshot:
                return existing
            if (
                not existing_has_snapshot
                and existing.get("phase") == "waiting-for-snapshot"
                and not candidate_waiting
            ):
                existing_is_newer_cycle = False

            # The newer cycle's ticker set is authoritative: a late older cycle
            # must neither drop tickers added by the newer cycle nor resurrect
            # tickers removed by the newer cycle (including an empty watchlist).
            authoritative_tickers = (
                set(existing_states)
                if (existing_is_newer_cycle and existing_has_snapshot)
                else set(cand_states)
            )

            authoritative_side = (
                "existing" if (existing_is_newer_cycle and existing_has_snapshot) else "candidate"
            )
            authoritative_snapshot_run_id = (
                existing.get("snapshotRunId")
                if authoritative_side == "existing"
                else candidate.get("snapshotRunId")
            )
            same_snapshot = existing.get("snapshotRunId") == candidate.get("snapshotRunId")
            final_states: dict[str, Any] = {}
            final_quotes: dict[str, Any] = {}
            preserved_tickers: set[str] = set()
            split_merged_tickers: set[str] = set()
            cross_snapshot_tickers: set[str] = set()
            reeval_live_inputs: dict[str, tuple[JsonObject, JsonObject]] = {}
            cand_fresh_tickers: set[str] = set()
            live_alert_src: dict[str, str] = {}
            non_live_alert_src: dict[str, str] = {}
            for ticker in sorted(authoritative_tickers):
                ex_ts = existing_states.get(ticker)
                cand_ts = cand_states.get(ticker)
                ex_quote = existing_quotes.get(ticker)
                cand_quote = cand_quotes.get(ticker)
                if cand_ts is None:
                    if isinstance(ex_ts, dict):
                        preserved_tickers.add(ticker)
                        final_states[ticker] = dict(ex_ts)
                        if isinstance(ex_quote, dict):
                            final_quotes[ticker] = dict(ex_quote)
                        live_alert_src[ticker] = "existing"
                        non_live_alert_src[ticker] = "existing"
                elif isinstance(ex_ts, dict) and isinstance(cand_ts, dict):
                    (
                        row_state,
                        row_quote,
                        row_live_src,
                        row_non_live_src,
                        was_split,
                        cand_quote_fresh,
                    ) = _merge_ticker_row(
                        ex_ts,
                        ex_quote,
                        cand_ts,
                        cand_quote,
                        same_snapshot=same_snapshot,
                        default_max_age=self._default_max_age_seconds,
                    )
                    auth_ts = ex_ts if authoritative_side == "existing" else cand_ts
                    held_changed = (
                        "held" in ex_ts
                        and "held" in cand_ts
                        and bool(ex_ts["held"]) != bool(cand_ts["held"])
                    )
                    if not same_snapshot or held_changed:
                        if "held" in auth_ts:
                            row_state["held"] = auth_ts["held"]
                        if not same_snapshot and row_non_live_src != authoritative_side:
                            row_non_live_src = authoritative_side
                            cross_snapshot_tickers.add(ticker)
                        if row_live_src not in {authoritative_side, "none"}:
                            # Never restore live-price alerts evaluated under an older snapshot
                            # (or stale held status); re-evaluate against the authoritative
                            # snapshot and retained quote before publishing, or withdraw them.
                            row_state.pop("alertEvalKey", None)
                            row_live_src = "none"
                            cross_snapshot_tickers.add(ticker)
                            if (
                                isinstance(row_quote, dict)
                                and row_quote.get("validForAlerts") is True
                                and row_quote.get("currentSession") is True
                                and row_state.get("status") == "fresh"
                            ):
                                reeval_live_inputs[ticker] = (dict(row_quote), dict(row_state))
                    final_states[ticker] = row_state
                    if row_quote is not None:
                        final_quotes[ticker] = row_quote
                    live_alert_src[ticker] = row_live_src
                    non_live_alert_src[ticker] = row_non_live_src
                    if was_split:
                        split_merged_tickers.add(ticker)
                    elif row_live_src == "existing" and row_non_live_src == "existing":
                        preserved_tickers.add(ticker)
                    if cand_quote_fresh:
                        cand_fresh_tickers.add(ticker)
                else:
                    final_states[ticker] = dict(cand_ts) if isinstance(cand_ts, dict) else cand_ts
                    if isinstance(cand_quote, dict):
                        final_quotes[ticker] = dict(cand_quote)
                    live_alert_src[ticker] = "candidate"
                    non_live_alert_src[ticker] = "candidate"
                    if isinstance(cand_ts, dict) and cand_ts.get("status") == "fresh":
                        cand_fresh_tickers.add(ticker)

            final_alerts: dict[str, Any] = {}
            for src_name, src_alerts in (
                ("candidate", cand_alerts),
                ("existing", existing_alerts),
            ):
                for alert_id, alert in src_alerts.items():
                    if not isinstance(alert, dict):
                        continue
                    ticker = str(alert.get("ticker") or "").upper()
                    if ticker not in final_states:
                        continue
                    is_live_alert = alert.get("alertType") in _LIVE_PRICE_ALERT_TYPES
                    expected_src = (
                        live_alert_src.get(ticker)
                        if is_live_alert
                        else non_live_alert_src.get(ticker)
                    )
                    if expected_src == src_name:
                        final_alerts[alert_id] = dict(alert)

            if (
                reeval_live_inputs
                and isinstance(authoritative_snapshot_run_id, str)
                and authoritative_snapshot_run_id
            ):
                evaluator = (
                    alert_evaluator or self._alert_evaluator or self._default_reevaluate_alerts
                )
                auth_alerts = existing_alerts if authoritative_side == "existing" else cand_alerts
                other_alerts = cand_alerts if authoritative_side == "existing" else existing_alerts
                prev_for_first_seen = {**other_alerts, **auth_alerts}
                fallback_now = parse_utc_timestamp(
                    _max_iso_timestamp(
                        existing.get("lastAttemptAt"), candidate.get("lastAttemptAt")
                    )
                ) or self._now().astimezone(UTC)
                try:
                    reevaluated_by_ticker = evaluator(
                        authoritative_snapshot_run_id,
                        reeval_live_inputs,
                        prev_for_first_seen,
                        fallback_now,
                    )
                except Exception:
                    LOGGER.warning(
                        "cross-snapshot alert re-evaluation failed; withdrawing unverified live alerts",
                        exc_info=True,
                    )
                    reevaluated_by_ticker = None
                if isinstance(reevaluated_by_ticker, dict):
                    for ticker in sorted(reeval_live_inputs):
                        ticker_alerts = reevaluated_by_ticker.get(ticker)
                        if not isinstance(ticker_alerts, dict):
                            continue
                        for alert_id, alert in ticker_alerts.items():
                            if not isinstance(alert, dict):
                                continue
                            if str(alert.get("ticker") or "").upper() != ticker:
                                continue
                            if alert.get("alertType") in _LIVE_PRICE_ALERT_TYPES:
                                final_alerts[alert_id] = dict(alert)

            def _max_state_success(*, held_filter: bool | None = None) -> Any:
                best: Any = None
                for ts_row in final_states.values():
                    if not isinstance(ts_row, dict):
                        continue
                    if held_filter is not None and bool(ts_row.get("held")) != held_filter:
                        continue
                    best = _max_iso_timestamp(best, ts_row.get("lastSuccessAt"))
                return best

            non_preserved = set(final_states) - preserved_tickers - split_merged_tickers
            if split_merged_tickers:
                best_attempt = _max_iso_timestamp(
                    existing.get("lastAttemptAt"), candidate.get("lastAttemptAt")
                )
                if best_attempt is not None:
                    merged["lastAttemptAt"] = best_attempt
                open_states = [
                    ts_row
                    for ts_row in final_states.values()
                    if isinstance(ts_row, dict) and ts_row.get("status") != "closed"
                ]
                all_open_fresh = bool(open_states) and all(
                    ts_row.get("status") == "fresh" for ts_row in open_states
                )
                derived_success = _max_state_success()
                if all_open_fresh and derived_success is not None:
                    merged["lastSuccessAt"] = derived_success
                elif existing.get("lastSuccessAt") is not None:
                    merged["lastSuccessAt"] = existing["lastSuccessAt"]
                else:
                    merged.pop("lastSuccessAt", None)
                if (
                    any(
                        isinstance(ts_row, dict) and ts_row.get("status") == "fresh"
                        for ts_row in open_states
                    )
                    and not all_open_fresh
                    and derived_success is not None
                ):
                    merged["lastPartialSuccessAt"] = derived_success
                elif existing.get("lastPartialSuccessAt") is not None:
                    merged["lastPartialSuccessAt"] = existing["lastPartialSuccessAt"]
                else:
                    merged.pop("lastPartialSuccessAt", None)
                for group_key, is_held in (
                    ("heldUpdatedAt", True),
                    ("watchlistUpdatedAt", False),
                ):
                    group_split = any(
                        isinstance(final_states[t], dict)
                        and bool(final_states[t].get("held")) == is_held
                        for t in split_merged_tickers
                    )
                    group_cand_fresh = any(
                        isinstance(final_states[t], dict)
                        and bool(final_states[t].get("held")) == is_held
                        for t in cand_fresh_tickers
                    )
                    if group_split:
                        group_open = [
                            ts_row
                            for ts_row in final_states.values()
                            if isinstance(ts_row, dict)
                            and bool(ts_row.get("held")) == is_held
                            and ts_row.get("status") != "closed"
                        ]
                        group_all_fresh = bool(group_open) and all(
                            ts_row.get("status") == "fresh" for ts_row in group_open
                        )
                        group_success = _max_state_success(held_filter=is_held)
                        if group_all_fresh and group_success is not None:
                            merged[group_key] = group_success
                        elif existing.get(group_key) is not None:
                            merged[group_key] = existing[group_key]
                        else:
                            merged.pop(group_key, None)
                    elif group_cand_fresh:
                        best_group = _max_iso_timestamp(
                            existing.get(group_key), candidate.get(group_key)
                        )
                        if best_group is not None:
                            merged[group_key] = best_group
                    elif existing.get(group_key) is not None:
                        merged[group_key] = existing[group_key]
                    else:
                        merged.pop(group_key, None)
            elif (preserved_tickers or existing_is_newer_cycle) and not non_preserved:
                for ts_key in (
                    "lastAttemptAt",
                    "lastSuccessAt",
                    "lastPartialSuccessAt",
                    "heldUpdatedAt",
                    "watchlistUpdatedAt",
                ):
                    if existing.get(ts_key) is not None:
                        merged[ts_key] = existing[ts_key]
                    else:
                        merged.pop(ts_key, None)
            else:
                non_preserved_held = any(
                    isinstance(final_states[t], dict) and bool(final_states[t].get("held"))
                    for t in non_preserved
                )
                non_preserved_watchlist = any(
                    isinstance(final_states[t], dict) and not bool(final_states[t].get("held"))
                    for t in non_preserved
                )
                for ts_key in ("lastAttemptAt", "lastSuccessAt", "lastPartialSuccessAt"):
                    best = _max_iso_timestamp(existing.get(ts_key), candidate.get(ts_key))
                    if best is not None:
                        merged[ts_key] = best
                if non_preserved_held or not (preserved_tickers or existing_is_newer_cycle):
                    best_held = _max_iso_timestamp(
                        existing.get("heldUpdatedAt"), candidate.get("heldUpdatedAt")
                    )
                    if best_held is not None:
                        merged["heldUpdatedAt"] = best_held
                elif existing.get("heldUpdatedAt") is not None:
                    merged["heldUpdatedAt"] = existing["heldUpdatedAt"]
                else:
                    merged.pop("heldUpdatedAt", None)
                if non_preserved_watchlist or not (preserved_tickers or existing_is_newer_cycle):
                    best_watch = _max_iso_timestamp(
                        existing.get("watchlistUpdatedAt"), candidate.get("watchlistUpdatedAt")
                    )
                    if best_watch is not None:
                        merged["watchlistUpdatedAt"] = best_watch
                elif existing.get("watchlistUpdatedAt") is not None:
                    merged["watchlistUpdatedAt"] = existing["watchlistUpdatedAt"]
                else:
                    merged.pop("watchlistUpdatedAt", None)

            merged["tickerStates"] = final_states
            merged["quotes"] = final_quotes
            merged["alerts"] = final_alerts

            if (
                preserved_tickers
                or split_merged_tickers
                or cross_snapshot_tickers
                or (existing_is_newer_cycle and existing_has_snapshot)
            ):
                valid_count = sum(
                    1
                    for row in final_quotes.values()
                    if isinstance(row, dict)
                    and row.get("validForAlerts") is True
                    and row.get("currentSession") is True
                )
                failed_tickers = [
                    t
                    for t, ts in final_states.items()
                    if isinstance(ts, dict)
                    and ts.get("status") in {"stale", "never_succeeded", "unknown"}
                ]
                fresh_tickers = [
                    t
                    for t, ts in final_states.items()
                    if isinstance(ts, dict) and ts.get("status") == "fresh"
                ]
                closed_tickers = [
                    t
                    for t, ts in final_states.items()
                    if isinstance(ts, dict) and ts.get("status") == "closed"
                ]
                open_count = len(final_states) - len(closed_tickers)
                failed_reasons: list[FreshnessReasonCode] = [
                    final_states[t]["reason"]
                    for t in failed_tickers
                    if isinstance(final_states[t].get("reason"), str)
                ]
                if existing_is_newer_cycle:
                    if existing.get("cycleStartedAt") is not None:
                        merged["cycleStartedAt"] = existing["cycleStartedAt"]
                    if existing.get("snapshotRunId") is not None:
                        merged["snapshotRunId"] = existing["snapshotRunId"]
                if not final_states:
                    merged["phase"] = "idle"
                    merged["lastError"] = None
                elif open_count == 0:
                    merged["phase"] = "paused"
                    merged["lastError"] = None
                elif failed_tickers and fresh_tickers:
                    merged["phase"] = "partial"
                    merged["lastError"] = _error_summary(
                        failed_reasons,
                        partial=True,
                        failed_count=len(failed_tickers),
                        open_count=open_count,
                    )
                elif failed_tickers:
                    merged["phase"] = "error"
                    merged["lastError"] = _error_summary(
                        failed_reasons,
                        partial=False,
                        failed_count=len(failed_tickers),
                        open_count=open_count,
                    )
                else:
                    merged["phase"] = "idle"
                    merged["lastError"] = None
                merged.update(
                    {
                        "quoteCount": valid_count,
                        "validQuoteCount": valid_count,
                        "retainedQuoteCount": len(final_quotes),
                        "failedQuoteCount": len(failed_tickers),
                        "closedQuoteCount": len(closed_tickers),
                        "activeAlertCount": len(final_alerts),
                    }
                )

            self.save(merged)
            return merged

    def _effective_max_age(
        self,
        payload: JsonObject,
        ticker_key: str,
        row: JsonObject,
        max_age_seconds: int | None,
    ) -> int:
        if max_age_seconds is not None:
            return max(1, int(max_age_seconds))
        row_max_age = row.get("maxAgeSeconds")
        if isinstance(row_max_age, int) and not isinstance(row_max_age, bool) and row_max_age > 0:
            return row_max_age
        ticker_states = payload.get("tickerStates")
        ts = ticker_states.get(ticker_key) if isinstance(ticker_states, dict) else None
        if isinstance(ts, dict) and isinstance(ts.get("held"), bool):
            key = "heldIntervalSeconds" if ts["held"] else "watchlistIntervalSeconds"
            interval = payload.get(key)
            if isinstance(interval, int) and not isinstance(interval, bool) and interval > 0:
                return max(interval * 3, self._default_max_age_seconds)
        return self._default_max_age_seconds

    def last_valid_quote(
        self,
        ticker: str,
        *,
        pinned: Any,
        unit: str,
        snapshot_run_id: str | None = None,
    ) -> tuple[float, str] | None:
        """Return the last retained valid historical price and timestamp, even if stale or closed."""

        payload = self.load()
        if snapshot_run_id is not None and payload.get("snapshotRunId") != snapshot_run_id:
            return None
        quotes = payload.get("quotes")
        if not isinstance(quotes, dict):
            return None
        row = quotes.get(ticker.upper())
        return convert_quote_row(ticker, row, pinned=pinned, unit=unit)

    def quote(
        self,
        ticker: str,
        *,
        snapshot_run_id: str,
        pinned: Any,
        unit: str,
        now: datetime | None = None,
        calendar_provider: SessionCalendarProvider | None = None,
        max_age_seconds: int | None = None,
    ) -> tuple[float, str] | None:
        """Return a live quote eligible to trigger alerts for the current open exchange session."""

        payload = self.load()
        if payload.get("snapshotRunId") != snapshot_run_id:
            return None
        quotes = payload.get("quotes")
        if not isinstance(quotes, dict):
            return None
        ticker_key = ticker.upper()
        row = quotes.get(ticker_key)
        if not isinstance(row, dict):
            return None
        if row.get("validForAlerts") is not True or row.get("currentSession") is not True:
            return None
        converted = convert_quote_row(ticker, row, pinned=pinned, unit=unit)
        if converted is None:
            return None
        utc_now = (now if now is not None else self._now()).astimezone(UTC)
        observed_at = parse_utc_timestamp(converted[1])
        if observed_at is None:
            return None
        if (observed_at - utc_now).total_seconds() > DEFAULT_FUTURE_SKEW_SECONDS:
            return None
        effective_max_age = self._effective_max_age(payload, ticker_key, row, max_age_seconds)
        if (utc_now - observed_at).total_seconds() > effective_max_age:
            return None
        calendar = row.get("calendar") or resolve_session_calendar(
            pinned.venue(*row_claims(ticker, row))
        )
        if not isinstance(calendar, str) or not calendar:
            return None
        provider = calendar_provider or self._calendar_provider or ApiSessionCalendarProvider()
        clock = classify_session_clock(calendar, utc_now, provider)
        if (
            clock is None
            or not clock.is_open
            or clock.current_session is None
            or not clock.current_session.contains_observation(observed_at)
        ):
            return None
        return converted


def _closed_reason(clock: MarketClockState | None) -> FreshnessReasonCode:
    if clock is None:
        return "market_closed"
    if clock.in_break:
        return "market_break"
    if clock.is_holiday:
        return "holiday"
    if clock.is_early_close:
        return "early_close"
    return "market_closed"


def _error_summary(
    failed_reasons: list[FreshnessReasonCode],
    *,
    partial: bool,
    failed_count: int,
    open_count: int,
) -> str:
    if partial:
        return f"partial_quote_response ({failed_count}/{open_count} failed)"
    unique = set(failed_reasons)
    if unique == {"empty_response"}:
        return "empty_quote_response"
    if unique and unique <= _STALE_REASONS:
        return "stale_quote_response"
    if len(unique) == 1:
        return next(iter(unique))
    return f"quote_refresh_failed ({failed_count}/{open_count} failed)"


class AlertMonitor:
    """Refreshes prices and alert state without running the research pipeline."""

    def __init__(
        self,
        store: ArtifactStore,
        research: ResearchLedger,
        live_store: LiveAlertStore,
        *,
        enabled: bool,
        held_interval_seconds: int = 300,
        watchlist_interval_seconds: int = 900,
        quote_provider: QuoteProvider | None = None,
        calendar_provider: SessionCalendarProvider | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay_seconds: float = 0.0,
        quote_max_age_seconds: int | None = None,
        future_skew_seconds: int = DEFAULT_FUTURE_SKEW_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if retry_delay_seconds < 0:
            raise ValueError("retry_delay_seconds must be non-negative")
        self.store = store
        self.research = research
        self.live_store = live_store
        self.enabled = enabled
        self.held_interval_seconds = held_interval_seconds
        self.watchlist_interval_seconds = watchlist_interval_seconds
        self.quote_provider = quote_provider or YFinanceQuoteProvider()
        self.calendar_provider: SessionCalendarProvider = (
            calendar_provider or ApiSessionCalendarProvider()
        )
        self.max_retries = max_retries
        self.retry_delay_seconds = retry_delay_seconds
        self.quote_max_age_seconds = quote_max_age_seconds
        self.future_skew_seconds = future_skew_seconds
        self._now = now or (lambda: datetime.now(UTC))
        self.enabled_at: datetime | None = self._now().astimezone(UTC) if self.enabled else None
        self._cycle_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _monitoring_window(now: datetime) -> bool:
        """Fallback window used only for listings without a resolvable exchange calendar."""

        utc = now.astimezone(UTC)
        return utc.weekday() < 5 and time(12, 30) <= utc.time() <= time(22, 30)

    @staticmethod
    def _elapsed(value: Any, now: datetime) -> float:
        observed = parse_utc_timestamp(value)
        if observed is None:
            return math.inf
        return max((now - observed).total_seconds(), 0.0)

    def _interval_for(self, *, held: bool) -> int:
        return self.held_interval_seconds if held else self.watchlist_interval_seconds

    def _max_age_for(self, *, held: bool) -> int:
        if self.quote_max_age_seconds is not None:
            return self.quote_max_age_seconds
        interval = self._interval_for(held=held)
        return max(interval * 3, DEFAULT_MIN_QUOTE_MAX_AGE_SECONDS)

    def _pin_and_calendar(
        self,
        item: Any,
        manifest: SnapshotManifest,
    ) -> tuple[Any | None, str | None, FreshnessReasonCode | None]:
        ticker = str(item.ticker).strip().upper()
        pinned = None
        pin_fn = getattr(self.research, "pin_listing", None)
        if callable(pin_fn):
            try:
                pinned = pin_fn(ticker, manifest)
            except _ARTIFACT_PIN_ERRORS:
                LOGGER.warning("alert monitor skipping unreadable listing artifact")
                return None, None, "artifact_unreadable"
            except (FileNotFoundError, KeyError, TypeError, ValueError):
                pinned = None
            except Exception:
                LOGGER.warning("alert monitor listing resolution failed", exc_info=True)
                return None, None, "artifact_unreadable"
        if pinned is not None:
            if pinned.base_venue.conflict:
                return pinned, None, None
            pinned_calendar = resolve_session_calendar(pinned.base_venue)
            if pinned_calendar:
                return pinned, pinned_calendar, None
        exchange = getattr(item, "exchange", "") or ""
        bloomberg = getattr(item, "bloomberg_ticker", "") or ""
        exchange_source = getattr(item, "exchange_source", None)
        resolved = resolve_venue(
            ticker, *watchlist_claims(ticker, exchange, bloomberg, exchange_source)
        )
        return pinned, resolve_session_calendar(resolved), None

    def _clock_for(
        self,
        calendar: str | None,
        now: datetime,
        cache: dict[str, MarketClockState | None],
    ) -> MarketClockState | None:
        return classify_session_clock(calendar, now, self.calendar_provider, cache)

    def _ticker_open(self, clock: MarketClockState | None, now: datetime) -> bool:
        if clock is not None:
            return clock.is_open
        return self._monitoring_window(now)

    def _existing_quote_valid_for_alerts(
        self,
        row: Any,
        ticker_state: JsonObject,
        *,
        clock: MarketClockState | None,
        now: datetime,
        max_age_seconds: int,
    ) -> bool:
        if not isinstance(row, dict):
            return False
        if clock is None or not clock.is_open or clock.current_session is None:
            return False
        if ticker_state.get("status") in {"stale", "never_succeeded", "closed", "unknown"}:
            return False
        price = row.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            return False
        if not math.isfinite(price) or price <= 0:
            return False
        currency = row.get("currency")
        if not isinstance(currency, str) or not currency.strip():
            return False
        as_of = parse_utc_timestamp(row.get("asOf"))
        if as_of is None:
            return False
        if (as_of - now).total_seconds() > self.future_skew_seconds:
            return False
        if (now - as_of).total_seconds() > max_age_seconds:
            return False
        return clock.current_session.contains_observation(as_of)

    def _validate_quote(
        self,
        ticker: str,
        observed: Any,
        *,
        previous_quote: Any,
        pinned: Any | None,
        clock: MarketClockState | None,
        clock_cache: dict[str, MarketClockState | None],
        now: datetime,
        max_age_seconds: int,
    ) -> tuple[JsonObject | None, FreshnessReasonCode | None, MarketClockState | None]:
        if clock is not None and (not clock.is_open or clock.current_session is None):
            return None, "market_closed", clock
        if not isinstance(observed, dict) or not observed:
            return None, "empty_response", clock
        price = observed.get("price")
        if (
            isinstance(price, bool)
            or not isinstance(price, (int, float))
            or not math.isfinite(price)
            or price <= 0
        ):
            return None, "invalid_quote", clock
        currency = observed.get("currency")
        if not isinstance(currency, str) or not currency.strip():
            return None, "invalid_quote", clock
        as_of = parse_utc_timestamp(observed.get("asOf"))
        if as_of is None:
            return None, "invalid_quote", clock
        if (as_of - now).total_seconds() > self.future_skew_seconds:
            return None, "invalid_quote", clock
        if pinned is not None and pinned.venue(*row_claims(ticker, observed)).conflict:
            return None, "venue_conflict", clock

        effective_clock = clock
        if effective_clock is None:
            inferred_venue = (
                pinned.venue(*row_claims(ticker, observed))
                if pinned is not None
                else resolve_venue(ticker, *row_claims(ticker, observed))
            )
            inferred_calendar = resolve_session_calendar(inferred_venue)
            if inferred_calendar:
                effective_clock = self._clock_for(inferred_calendar, now, clock_cache)

        if effective_clock is None:
            return None, "unknown_exchange", None
        if not effective_clock.is_open or effective_clock.current_session is None:
            return None, "market_closed", effective_clock
        if not effective_clock.current_session.contains_observation(as_of):
            return None, "wrong_session_quote", effective_clock

        if isinstance(previous_quote, dict):
            prev_as_of = parse_utc_timestamp(previous_quote.get("asOf"))
            if prev_as_of is not None and as_of < prev_as_of:
                return None, "regressed_quote", effective_clock

        if (now - as_of).total_seconds() > max_age_seconds:
            return None, "stale_quote", effective_clock

        session_date = effective_clock.current_session.session_date
        valid_row: JsonObject = {
            **observed,
            "price": float(price),
            "asOf": observed["asOf"],
            "currency": currency.strip(),
            "calendar": effective_clock.calendar,
            "sessionDate": session_date,
            "maxAgeSeconds": max_age_seconds,
            "fetchedAt": now.isoformat(),
            "currentSession": True,
            "validForAlerts": True,
        }
        return valid_row, None, effective_clock

    def _ticker_due(
        self,
        *,
        held: bool,
        clock: MarketClockState | None,
        ticker_state: JsonObject,
        state: JsonObject,
        previous_phase: str | None,
        now: datetime,
        force: bool,
    ) -> bool:
        if force:
            return clock is None or clock.is_open
        if not self._ticker_open(clock, now):
            return False
        if not ticker_state:
            return True
        if ticker_state.get("reason") == "artifact_unreadable":
            return True
        current_calendar = clock.calendar if clock is not None else None
        prev_calendar = ticker_state.get("calendar")
        if current_calendar and prev_calendar and current_calendar != prev_calendar:
            return True
        current_session_date = (
            clock.current_session.session_date
            if clock is not None and clock.current_session is not None
            else None
        )
        prev_session_date = ticker_state.get("lastAttemptSessionDate") or ticker_state.get(
            "sessionDate"
        )
        if current_session_date and prev_session_date and current_session_date != prev_session_date:
            return True
        interval = self._interval_for(held=held)
        group_key = "heldUpdatedAt" if held else "watchlistUpdatedAt"
        if (
            previous_phase == "idle"
            and ticker_state.get("status") == "fresh"
            and self._elapsed(state.get(group_key), now) >= interval
        ):
            return True
        next_attempt = parse_utc_timestamp(ticker_state.get("nextAttemptAt"))
        last_attempt = parse_utc_timestamp(ticker_state.get("lastAttemptAt"))
        if last_attempt is not None:
            interval_deadline = last_attempt + timedelta(seconds=interval)
            next_attempt = (
                min(next_attempt, interval_deadline)
                if next_attempt is not None
                else interval_deadline
            )
        if next_attempt is not None and now < next_attempt:
            return False
        last_success = parse_utc_timestamp(ticker_state.get("lastSuccessAt"))
        if last_success is None:
            return True
        if (
            clock is not None
            and clock.current_session is not None
            and last_success < clock.current_session.open_at
        ):
            return True
        return (now - last_success).total_seconds() >= interval

    def _alerts_accepts_live_price(self) -> bool:
        try:
            params = inspect.signature(self.research.alerts).parameters
        except (TypeError, ValueError):
            return False
        return "require_live_price" in params and "live_quote_row" in params

    @staticmethod
    def _retained_non_live_alerts(
        previous_alerts: JsonObject,
        *,
        allowed_tickers: set[str],
    ) -> dict[str, JsonObject]:
        retained: dict[str, JsonObject] = {}
        for alert_id, item in previous_alerts.items():
            if not isinstance(item, dict):
                continue
            ticker = str(item.get("ticker") or "").upper()
            alert_type = item.get("alertType")
            if ticker in allowed_tickers and alert_type not in _LIVE_PRICE_ALERT_TYPES:
                retained[alert_id] = dict(item)
        return retained

    def _freshness_signature(
        self,
        manifest: SnapshotManifest,
        eval_now: datetime,
    ) -> Any:
        status_fn = getattr(self.research, "status", None)
        if callable(status_fn):
            try:
                status = status_fn(manifest, now=eval_now)
            except TypeError:
                try:
                    status = status_fn(manifest)
                except Exception:
                    return eval_now.date().isoformat()
            except Exception:
                return eval_now.date().isoformat()
            artifacts = getattr(status, "artifacts", None)
            if isinstance(artifacts, list):
                return sorted(
                    [
                        str(artifact.kind),
                        str(artifact.freshness),
                        (
                            round(artifact.age_days)
                            if artifact.freshness == "stale" and artifact.age_days is not None
                            else None
                        ),
                    ]
                    for artifact in artifacts
                    if getattr(artifact, "kind", None)
                    in {"market", "technical", "options", "valuation"}
                )
        return eval_now.date().isoformat()

    @staticmethod
    def _ticker_alert_eval_key(
        *,
        manifest_run_id: str,
        ticker: str,
        item: Any,
        held: bool,
        pinned: Any | None,
        calendar: str | None,
        clock: MarketClockState | None,
        live_row: JsonObject | None,
        freshness_sig: Any,
        supports_live_param: bool,
    ) -> str:
        session_ref = clock.current_session or clock.latest_session if clock is not None else None
        venue_sig = None
        base_venue = getattr(pinned, "base_venue", None) if pinned is not None else None
        if base_venue is not None:
            venues = getattr(base_venue, "venues", ()) or ()
            venue_sig = [
                sorted(str(v) for v in venues),
                getattr(base_venue, "mic", None),
                getattr(base_venue, "calendar", None),
                bool(getattr(base_venue, "conflict", False)),
            ]
        quote_sig = (
            [
                live_row.get("price"),
                live_row.get("asOf"),
                live_row.get("currency"),
                live_row.get("calendar"),
                live_row.get("sessionDate"),
                live_row.get("exchange"),
                live_row.get("provider_venue"),
            ]
            if isinstance(live_row, dict)
            else None
        )
        payload = {
            "v": 1,
            "runId": manifest_run_id,
            "ticker": ticker,
            "held": held,
            "exchange": str(getattr(item, "exchange", "") or ""),
            "exchangeSource": getattr(item, "exchange_source", None),
            "bloomberg": str(getattr(item, "bloomberg_ticker", "") or ""),
            "venue": venue_sig,
            "calendar": calendar,
            "marketOpen": bool(clock.is_open) if clock is not None else None,
            "sessionDate": session_ref.session_date if session_ref is not None else None,
            "liveQuote": quote_sig,
            "freshness": freshness_sig,
            "liveParam": supports_live_param,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
        return hashlib.sha256(encoded).hexdigest()[:32]

    def _evaluate_alerts(
        self,
        *,
        unique_items: dict[str, Any],
        held_set: set[str],
        valid_alert_tickers: set[str],
        pins: dict[str, Any | None],
        calendars: dict[str, str | None],
        clocks: dict[str, MarketClockState | None],
        quotes: dict[str, JsonObject],
        ticker_states: dict[str, JsonObject],
        manifest: SnapshotManifest,
        previous_alerts: JsonObject,
        eval_now: datetime,
        skip_tickers: set[str] | None = None,
        force: bool = False,
    ) -> tuple[dict[str, JsonObject], bool]:
        supports_live_param = self._alerts_accepts_live_price()
        skipped = skip_tickers or set()
        all_alerts: list[ResearchAlert] = []
        reused_alerts: dict[str, JsonObject] = {}
        failed_tickers: set[str] = set()
        alert_error = False
        now_iso = eval_now.isoformat()
        freshness_sig = self._freshness_signature(manifest, eval_now)
        trigger_clocks: dict[tuple[str | None, datetime], MarketClockState | None] = {}
        targets = sorted(unique_items) if supports_live_param else sorted(valid_alert_tickers)
        for ticker in targets:
            if ticker in skipped:
                ts = ticker_states.get(ticker)
                if isinstance(ts, dict):
                    ts.pop("alertEvalKey", None)
                continue
            live_row: JsonObject | None = None
            trigger_now = eval_now
            if ticker in valid_alert_tickers:
                trigger_now = self._now().astimezone(UTC)
                cal_name = calendars.get(ticker)
                t_key = (cal_name, trigger_now)
                if t_key in trigger_clocks:
                    trigger_clock = trigger_clocks[t_key]
                else:
                    trigger_clock = self._clock_for(cal_name, trigger_now, {})
                    trigger_clocks[t_key] = trigger_clock
                clocks[ticker] = trigger_clock
                row = quotes.get(ticker)
                ts = ticker_states.get(ticker, {})
                if isinstance(row, dict) and self._existing_quote_valid_for_alerts(
                    row,
                    ts,
                    clock=trigger_clock,
                    now=trigger_now,
                    max_age_seconds=self._max_age_for(held=ticker in held_set),
                ):
                    live_row = row
                else:
                    valid_alert_tickers.discard(ticker)
                    if isinstance(row, dict):
                        row["currentSession"] = False
                        row["validForAlerts"] = False
                    if trigger_clock is not None and not trigger_clock.is_open:
                        session_ref = trigger_clock.current_session or trigger_clock.latest_session
                        ticker_states[ticker] = {
                            **ts,
                            "status": "closed",
                            "reason": _closed_reason(trigger_clock),
                            "marketOpen": False,
                            "sessionDate": (
                                session_ref.session_date if session_ref is not None else None
                            ),
                        }
                    if not supports_live_param:
                        continue

            ts_entry = ticker_states.get(ticker)
            eval_key = self._ticker_alert_eval_key(
                manifest_run_id=manifest.run_id,
                ticker=ticker,
                item=unique_items[ticker],
                held=ticker in held_set,
                pinned=pins.get(ticker),
                calendar=calendars.get(ticker),
                clock=clocks.get(ticker),
                live_row=live_row,
                freshness_sig=freshness_sig,
                supports_live_param=supports_live_param,
            )
            if (
                not force
                and isinstance(ts_entry, dict)
                and ts_entry.get("alertEvalKey") == eval_key
                and not ts_entry.get("alertEvalFailed")
            ):
                for alert_id, item in previous_alerts.items():
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("ticker") or "").upper() != ticker:
                        continue
                    if live_row is None and item.get("alertType") in _LIVE_PRICE_ALERT_TYPES:
                        continue
                    reused_alerts[alert_id] = {
                        **item,
                        "firstSeenAt": item.get("firstSeenAt") or now_iso,
                        "lastSeenAt": now_iso,
                    }
                continue

            try:
                if supports_live_param:
                    all_alerts.extend(
                        self.research.alerts(
                            ticker,
                            manifest,
                            live_quote_row=live_row,
                            require_live_price=True,
                            now=trigger_now,
                            calendar_provider=self.calendar_provider,
                        )
                    )
                else:
                    all_alerts.extend(self.research.alerts(ticker, manifest))
            except Exception:
                alert_error = True
                failed_tickers.add(ticker)
                if isinstance(ts_entry, dict):
                    ts_entry.pop("alertEvalKey", None)
                    ts_entry["alertEvalFailed"] = True
            else:
                if isinstance(ts_entry, dict):
                    ts_entry["alertEvalKey"] = eval_key
                    ts_entry.pop("alertEvalFailed", None)

        serialized = self._serialize_alerts(all_alerts, previous_alerts, now_iso)
        for alert_id, item in reused_alerts.items():
            serialized.setdefault(alert_id, item)
        preserve_for = (
            failed_tickers | skipped
            if supports_live_param
            else (set(unique_items) - valid_alert_tickers) | failed_tickers | skipped
        )
        if preserve_for:
            for alert_id, item in self._retained_non_live_alerts(
                previous_alerts, allowed_tickers=preserve_for
            ).items():
                serialized.setdefault(alert_id, item)
        return serialized, alert_error

    def _serialize_alerts(
        self,
        alerts: list[ResearchAlert],
        previous: JsonObject,
        now_iso: str,
    ) -> dict[str, JsonObject]:
        return _serialize_alert_items(alerts, previous, now_iso)

    def _resolve_manifest_for_merge(
        self,
        snapshot_run_id: str,
        current_manifest: SnapshotManifest | None,
    ) -> SnapshotManifest | None:
        if current_manifest is not None and current_manifest.run_id == snapshot_run_id:
            return current_manifest
        load_fn = getattr(self.store, "load_manifest", None)
        if callable(load_fn):
            try:
                return load_fn(snapshot_run_id)
            except Exception:
                return None
        try:
            latest = self.store.latest_manifest()
        except Exception:
            return None
        if latest is not None and latest.run_id == snapshot_run_id:
            return latest
        return None

    def _reevaluate_merged_live_alerts(
        self,
        snapshot_run_id: str,
        ticker_inputs: dict[str, tuple[JsonObject, JsonObject]],
        previous_alerts: JsonObject,
        eval_now: datetime,
        *,
        current_manifest: SnapshotManifest | None = None,
    ) -> dict[str, dict[str, JsonObject] | None] | None:
        if not self._alerts_accepts_live_price():
            return None
        manifest = self._resolve_manifest_for_merge(snapshot_run_id, current_manifest)
        if manifest is None:
            return None
        current_now = self._now().astimezone(UTC)
        clock_cache: dict[tuple[str | None, datetime], MarketClockState | None] = {}
        results: dict[str, dict[str, JsonObject] | None] = {}
        for ticker, (quote_row, row_state) in ticker_inputs.items():
            row_now = parse_utc_timestamp(row_state.get("lastAttemptAt")) or eval_now
            trigger_now = max(row_now, current_now)
            cal_name = quote_row.get("calendar") or row_state.get("calendar")
            cal_str = cal_name if isinstance(cal_name, str) and cal_name else None
            c_key = (cal_str, trigger_now)
            if c_key not in clock_cache:
                clock_cache[c_key] = self._clock_for(cal_str, trigger_now, {})
            max_age = self._max_age_for(held=bool(row_state.get("held")))
            if not self._existing_quote_valid_for_alerts(
                quote_row,
                row_state,
                clock=clock_cache[c_key],
                now=trigger_now,
                max_age_seconds=max_age,
            ):
                results[ticker] = {}
                continue
            try:
                alerts = self.research.alerts(
                    ticker,
                    manifest,
                    live_quote_row=quote_row,
                    require_live_price=True,
                    now=trigger_now,
                    calendar_provider=self.calendar_provider,
                )
            except Exception:
                results[ticker] = None
                continue
            live_only = [item for item in alerts if item.alert_type in _LIVE_PRICE_ALERT_TYPES]
            results[ticker] = _serialize_alert_items(
                live_only, previous_alerts, trigger_now.isoformat()
            )
        return results

    def _commit_state(
        self,
        state: JsonObject,
        manifest: SnapshotManifest | None,
    ) -> JsonObject:
        def _evaluator(
            snapshot_run_id: str,
            ticker_inputs: dict[str, tuple[JsonObject, JsonObject]],
            previous_alerts: JsonObject,
            eval_now: datetime,
        ) -> dict[str, dict[str, JsonObject] | None] | None:
            return self._reevaluate_merged_live_alerts(
                snapshot_run_id,
                ticker_inputs,
                previous_alerts,
                eval_now,
                current_manifest=manifest,
            )

        return self.live_store.merge_save(state, alert_evaluator=_evaluator)

    def run_once(self, *, force: bool = False) -> JsonObject:
        with self._cycle_lock:
            return self._run_cycle(force=force)

    def _run_cycle(self, *, force: bool = False) -> JsonObject:
        started_at = self._now().astimezone(UTC)
        started_iso = started_at.isoformat()
        state = self.live_store.load()
        previous_phase = state.get("phase") if isinstance(state.get("phase"), str) else None
        state.update(
            {
                "schemaVersion": 2,
                "enabled": self.enabled,
                "heldIntervalSeconds": self.held_interval_seconds,
                "watchlistIntervalSeconds": self.watchlist_interval_seconds,
                "maxRetries": self.max_retries,
                "cycleStartedAt": started_iso,
                "lastAttemptAt": started_iso,
            }
        )

        manifest = self.store.latest_manifest()
        if manifest is None:
            state.update({"phase": "waiting-for-snapshot", "lastError": None})
            return self.live_store.merge_save(state)

        instruments = list(self.research.instruments(manifest))
        unique_items: dict[str, Any] = {}
        held_set: set[str] = set()
        for item in instruments:
            ticker = str(item.ticker).strip().upper()
            if not ticker:
                continue
            unique_items[ticker] = item
            if getattr(item, "held", False):
                held_set.add(ticker)

        raw_quotes = state.get("quotes")
        quotes: dict[str, JsonObject] = (
            {
                str(k).upper(): dict(v)
                for k, v in raw_quotes.items()
                if isinstance(v, dict) and str(k).upper() in unique_items
            }
            if isinstance(raw_quotes, dict)
            else {}
        )
        raw_ticker_states = state.get("tickerStates")
        ticker_states: dict[str, JsonObject] = (
            {
                str(k).upper(): dict(v)
                for k, v in raw_ticker_states.items()
                if isinstance(v, dict) and str(k).upper() in unique_items
            }
            if isinstance(raw_ticker_states, dict)
            else {}
        )
        state["quotes"] = quotes
        state["tickerStates"] = ticker_states
        previous_alerts = state.get("alerts") if isinstance(state.get("alerts"), dict) else {}

        if not unique_items:
            state.update(
                {
                    "snapshotRunId": manifest.run_id,
                    "phase": "idle",
                    "lastError": None,
                    "alerts": {},
                    "quoteCount": 0,
                    "validQuoteCount": 0,
                    "retainedQuoteCount": 0,
                    "failedQuoteCount": 0,
                    "closedQuoteCount": 0,
                    "activeAlertCount": 0,
                }
            )
            return self.live_store.merge_save(state)

        clock_cache: dict[str, MarketClockState | None] = {}
        pins: dict[str, Any | None] = {}
        calendars: dict[str, str | None] = {}
        clocks: dict[str, MarketClockState | None] = {}
        open_tickers: list[str] = []
        closed_tickers: list[str] = []
        unknown_outside_window: list[str] = []
        unreadable_tickers: list[str] = []
        for ticker in sorted(unique_items):
            try:
                pinned, calendar, pin_error = self._pin_and_calendar(unique_items[ticker], manifest)
                clock = (
                    self._clock_for(calendar, started_at, clock_cache)
                    if pin_error is None
                    else None
                )
            except Exception:
                LOGGER.warning("alert monitor per-ticker setup failed", exc_info=True)
                pinned, calendar, clock, pin_error = None, None, None, "artifact_unreadable"
            pins[ticker] = pinned
            calendars[ticker] = calendar
            clocks[ticker] = clock
            if pin_error is not None:
                unreadable_tickers.append(ticker)
            elif clock is not None:
                if clock.is_open:
                    open_tickers.append(ticker)
                else:
                    closed_tickers.append(ticker)
            elif calendar is not None:
                # Known exchange calendar whose published schedule does not cover started_at.
                unknown_outside_window.append(ticker)
            elif self._monitoring_window(started_at):
                open_tickers.append(ticker)
            else:
                unknown_outside_window.append(ticker)

        unreadable_set = set(unreadable_tickers)
        unknown_set = set(unknown_outside_window)

        for ticker in unreadable_tickers:
            existing_quote = quotes.get(ticker)
            if isinstance(existing_quote, dict):
                existing_quote["currentSession"] = False
                existing_quote["validForAlerts"] = False
            prev_ts = ticker_states.get(ticker, {})
            had_success = bool(
                parse_utc_timestamp(prev_ts.get("lastSuccessAt")) is not None
                or (
                    isinstance(existing_quote, dict)
                    and parse_utc_timestamp(existing_quote.get("asOf")) is not None
                )
            )
            interval = self._interval_for(held=ticker in held_set)
            ticker_states[ticker] = {
                **prev_ts,
                "held": ticker in held_set,
                "calendar": prev_ts.get("calendar"),
                "status": "stale" if had_success else "never_succeeded",
                "reason": "artifact_unreadable",
                "marketOpen": None,
                "sessionDate": prev_ts.get("sessionDate"),
                "cycleStartedAt": started_iso,
                "lastAttemptAt": started_iso,
                "retriesExhausted": False,
                "nextAttemptAt": (started_at + timedelta(seconds=interval)).isoformat(),
            }
            ticker_states[ticker].pop("alertEvalKey", None)

        for ticker in closed_tickers:
            existing_quote = quotes.get(ticker)
            if isinstance(existing_quote, dict):
                existing_quote["currentSession"] = False
                existing_quote["validForAlerts"] = False
            prev_ts = ticker_states.get(ticker, {})
            clock = clocks[ticker]
            session_ref = (
                clock.current_session or clock.latest_session if clock is not None else None
            )
            ticker_states[ticker] = {
                **prev_ts,
                "held": ticker in held_set,
                "calendar": clock.calendar if clock is not None else prev_ts.get("calendar"),
                "status": "closed",
                "reason": _closed_reason(clock),
                "marketOpen": False,
                "sessionDate": session_ref.session_date if session_ref is not None else None,
                "cycleStartedAt": started_iso,
            }

        for ticker in unknown_outside_window:
            existing_quote = quotes.get(ticker)
            if isinstance(existing_quote, dict):
                existing_quote["currentSession"] = False
                existing_quote["validForAlerts"] = False
            prev_ts = ticker_states.get(ticker, {})
            ticker_states[ticker] = {
                **prev_ts,
                "held": ticker in held_set,
                "calendar": calendars.get(ticker),
                "status": "unknown",
                "reason": "unknown_exchange",
                "marketOpen": None,
                "sessionDate": None,
                "cycleStartedAt": started_iso,
            }

        if not force and not open_tickers:
            serialized_alerts, alert_error = self._evaluate_alerts(
                unique_items=unique_items,
                held_set=held_set,
                valid_alert_tickers=set(),
                pins=pins,
                calendars=calendars,
                clocks=clocks,
                quotes=quotes,
                ticker_states=ticker_states,
                manifest=manifest,
                previous_alerts=previous_alerts,
                eval_now=started_at,
                skip_tickers=unreadable_set,
                force=False,
            )
            failed_non_open = [*unknown_outside_window, *unreadable_tickers]
            non_open_reasons: list[FreshnessReasonCode] = [
                ticker_states[t]["reason"]
                for t in failed_non_open
                if isinstance(ticker_states.get(t, {}).get("reason"), str)
            ]
            state.update(
                {
                    "snapshotRunId": manifest.run_id,
                    "phase": ("error" if (alert_error or failed_non_open) else "paused"),
                    "lastError": (
                        "alert_evaluation_failed"
                        if alert_error
                        else (
                            _error_summary(
                                non_open_reasons,
                                partial=False,
                                failed_count=len(failed_non_open),
                                open_count=len(failed_non_open),
                            )
                            if failed_non_open
                            else None
                        )
                    ),
                    "alerts": serialized_alerts,
                    "quoteCount": 0,
                    "validQuoteCount": 0,
                    "retainedQuoteCount": len(quotes),
                    "failedQuoteCount": len(failed_non_open),
                    "closedQuoteCount": len(closed_tickers),
                    "activeAlertCount": len(serialized_alerts),
                }
            )
            return self._commit_state(state, manifest)

        due_tickers = [
            ticker
            for ticker in sorted(unique_items)
            if ticker not in unreadable_set
            and ticker not in unknown_set
            and self._ticker_due(
                held=ticker in held_set,
                clock=clocks[ticker],
                ticker_state=ticker_states.get(ticker, {}),
                state=state,
                previous_phase=previous_phase,
                now=started_at,
                force=force,
            )
        ]

        accepted: dict[str, JsonObject] = {}
        last_reason: dict[str, FreshnessReasonCode] = {}
        completed_at: dict[str, datetime] = {}
        attempts_by_ticker = dict.fromkeys(due_tickers, 0)
        total_attempts = 1 + self.max_retries

        pending = list(due_tickers)
        for attempt_index in range(total_attempts):
            if not pending:
                break
            if attempt_index > 0:
                if self.retry_delay_seconds > 0 and self._stop.wait(self.retry_delay_seconds):
                    break
                retry_now = self._now().astimezone(UTC)
                retry_cache: dict[str, MarketClockState | None] = {}
                still_open: list[str] = []
                for ticker in pending:
                    refreshed_clock = self._clock_for(calendars.get(ticker), retry_now, retry_cache)
                    clocks[ticker] = refreshed_clock
                    if refreshed_clock is not None and not refreshed_clock.is_open:
                        last_reason[ticker] = "market_closed"
                        completed_at[ticker] = retry_now
                    else:
                        still_open.append(ticker)
                pending = still_open
                if not pending:
                    break
            for ticker in pending:
                attempts_by_ticker[ticker] += 1
            try:
                prices = self.quote_provider.fetch(pending)
            except Exception:
                failed_now = self._now().astimezone(UTC)
                for ticker in pending:
                    last_reason[ticker] = "fetch_error"
                    completed_at[ticker] = failed_now
                continue
            observed_now = self._now().astimezone(UTC)
            if not isinstance(prices, dict):
                for ticker in pending:
                    last_reason[ticker] = "empty_response"
                    completed_at[ticker] = observed_now
                continue
            observed_cache: dict[str, MarketClockState | None] = {}
            next_pending: list[str] = []
            for ticker in pending:
                current_clock = self._clock_for(calendars.get(ticker), observed_now, observed_cache)
                valid_row, reason, effective_clock = self._validate_quote(
                    ticker,
                    prices.get(ticker),
                    previous_quote=quotes.get(ticker),
                    pinned=pins[ticker],
                    clock=current_clock,
                    clock_cache=observed_cache,
                    now=observed_now,
                    max_age_seconds=self._max_age_for(held=ticker in held_set),
                )
                clocks[ticker] = effective_clock
                if effective_clock is not None:
                    calendars[ticker] = effective_clock.calendar
                completed_at[ticker] = observed_now
                if valid_row is not None:
                    accepted[ticker] = valid_row
                    last_reason.pop(ticker, None)
                else:
                    failure_reason: FreshnessReasonCode = reason or "empty_response"
                    last_reason[ticker] = failure_reason
                    if failure_reason not in _NON_RETRYABLE_REASONS:
                        next_pending.append(ticker)
            pending = next_pending

        eval_now = self._now().astimezone(UTC)
        eval_iso = eval_now.isoformat()
        state["lastAttemptAt"] = eval_iso
        eval_cache: dict[str, MarketClockState | None] = {}
        for ticker in sorted(unique_items):
            if ticker in unreadable_set:
                continue
            clocks[ticker] = self._clock_for(calendars.get(ticker), eval_now, eval_cache)

        for ticker in due_tickers:
            held = ticker in held_set
            interval = self._interval_for(held=held)
            clock = clocks[ticker]
            prev_ts = ticker_states.get(ticker, {})
            done_at = completed_at.get(ticker, eval_now)
            done_iso = done_at.isoformat()
            if ticker in accepted:
                row = accepted[ticker]
                quotes[ticker] = row
                prev_eval_key = prev_ts.get("alertEvalKey")
                prev_eval_failed = prev_ts.get("alertEvalFailed")
                eval_meta = {
                    **({"alertEvalKey": prev_eval_key} if isinstance(prev_eval_key, str) else {}),
                    **({"alertEvalFailed": True} if prev_eval_failed else {}),
                }
                if clock is not None and not clock.is_open:
                    row["currentSession"] = False
                    row["validForAlerts"] = False
                    session_ref = clock.current_session or clock.latest_session
                    ticker_states[ticker] = {
                        **eval_meta,
                        "held": held,
                        "calendar": row.get("calendar"),
                        "status": "closed",
                        "reason": _closed_reason(clock),
                        "marketOpen": False,
                        "sessionDate": (
                            session_ref.session_date
                            if session_ref is not None
                            else row.get("sessionDate")
                        ),
                        "lastAttemptSessionDate": row.get("sessionDate"),
                        "cycleStartedAt": started_iso,
                        "lastAttemptAt": done_iso,
                        "lastSuccessAt": done_iso,
                        "lastValidPrice": row["price"],
                        "lastValidAsOf": row["asOf"],
                        "lastValidCurrency": row["currency"],
                        "lastValidSessionDate": row.get("sessionDate"),
                        "attemptsInCycle": attempts_by_ticker[ticker],
                        "retryCount": max(0, attempts_by_ticker[ticker] - 1),
                        "retriesExhausted": False,
                        "nextAttemptAt": (done_at + timedelta(seconds=interval)).isoformat(),
                    }
                else:
                    ticker_states[ticker] = {
                        **eval_meta,
                        "held": held,
                        "calendar": row.get("calendar"),
                        "status": "fresh",
                        "reason": None,
                        "marketOpen": True,
                        "sessionDate": row.get("sessionDate"),
                        "lastAttemptSessionDate": row.get("sessionDate"),
                        "cycleStartedAt": started_iso,
                        "lastAttemptAt": done_iso,
                        "lastSuccessAt": done_iso,
                        "lastValidPrice": row["price"],
                        "lastValidAsOf": row["asOf"],
                        "lastValidCurrency": row["currency"],
                        "lastValidSessionDate": row.get("sessionDate"),
                        "attemptsInCycle": attempts_by_ticker[ticker],
                        "retryCount": max(0, attempts_by_ticker[ticker] - 1),
                        "retriesExhausted": False,
                        "nextAttemptAt": (done_at + timedelta(seconds=interval)).isoformat(),
                    }
                continue

            reason = last_reason.get(ticker, "empty_response")
            existing_quote = quotes.get(ticker)
            if isinstance(existing_quote, dict):
                # Keep the last valid price and its timestamp; disable live alert triggers.
                existing_quote["currentSession"] = False
                existing_quote["validForAlerts"] = False

            if reason == "market_closed" or (clock is not None and not clock.is_open):
                session_ref = (
                    clock.current_session or clock.latest_session if clock is not None else None
                )
                ticker_states[ticker] = {
                    **prev_ts,
                    "held": held,
                    "calendar": clock.calendar if clock is not None else prev_ts.get("calendar"),
                    "status": "closed",
                    "reason": _closed_reason(clock),
                    "marketOpen": False,
                    "sessionDate": session_ref.session_date if session_ref is not None else None,
                    "cycleStartedAt": started_iso,
                    "lastAttemptAt": done_iso,
                }
                continue

            if reason == "unknown_exchange":
                ticker_states[ticker] = {
                    **prev_ts,
                    "held": held,
                    "calendar": None,
                    "status": "unknown",
                    "reason": "unknown_exchange",
                    "marketOpen": None,
                    "sessionDate": None,
                    "lastAttemptSessionDate": None,
                    "cycleStartedAt": started_iso,
                    "lastAttemptAt": done_iso,
                    "attemptsInCycle": attempts_by_ticker[ticker],
                    "retryCount": max(0, attempts_by_ticker[ticker] - 1),
                    "retriesExhausted": False,
                    "nextAttemptAt": (done_at + timedelta(seconds=interval)).isoformat(),
                }
                continue

            had_success = bool(
                parse_utc_timestamp(prev_ts.get("lastSuccessAt")) is not None
                or (
                    isinstance(existing_quote, dict)
                    and parse_utc_timestamp(existing_quote.get("asOf")) is not None
                )
            )
            session_ref = (
                clock.current_session or clock.latest_session if clock is not None else None
            )
            session_date = session_ref.session_date if session_ref is not None else None
            ticker_states[ticker] = {
                **prev_ts,
                "held": held,
                "calendar": clock.calendar if clock is not None else prev_ts.get("calendar"),
                "status": "stale" if had_success else "never_succeeded",
                "reason": reason,
                "marketOpen": True if clock is not None else None,
                "sessionDate": session_date,
                "lastAttemptSessionDate": session_date,
                "cycleStartedAt": started_iso,
                "lastAttemptAt": done_iso,
                "attemptsInCycle": attempts_by_ticker[ticker],
                "retryCount": max(0, attempts_by_ticker[ticker] - 1),
                "retriesExhausted": (
                    attempts_by_ticker[ticker] >= total_attempts
                    and reason not in _NON_RETRYABLE_REASONS
                ),
                "nextAttemptAt": (done_at + timedelta(seconds=interval)).isoformat(),
            }

        # Re-classify open/closed partitions at eval_now after all fetches and retries.
        open_tickers = []
        closed_tickers = []
        for ticker in sorted(unique_items):
            if ticker in unreadable_set:
                open_tickers.append(ticker)
                continue
            clock = clocks[ticker]
            if clock is not None:
                if clock.is_open:
                    open_tickers.append(ticker)
                else:
                    closed_tickers.append(ticker)
                    existing_quote = quotes.get(ticker)
                    if isinstance(existing_quote, dict):
                        existing_quote["currentSession"] = False
                        existing_quote["validForAlerts"] = False
                    if ticker not in due_tickers:
                        prev_ts = ticker_states.get(ticker, {})
                        session_ref = clock.current_session or clock.latest_session
                        ticker_states[ticker] = {
                            **prev_ts,
                            "held": ticker in held_set,
                            "calendar": clock.calendar,
                            "status": "closed",
                            "reason": _closed_reason(clock),
                            "marketOpen": False,
                            "sessionDate": (
                                session_ref.session_date if session_ref is not None else None
                            ),
                            "cycleStartedAt": started_iso,
                        }
            else:
                open_tickers.append(ticker)

        # Re-verify every open ticker at eval_now so quotes from earlier sessions, midday breaks,
        # unknown venues, or past max age can never trigger live alerts.
        valid_alert_tickers: set[str] = set()
        for ticker in open_tickers:
            if ticker in unreadable_set or ticker in unknown_set:
                continue
            row = quotes.get(ticker)
            ts = ticker_states.get(ticker, {})
            if ticker in ticker_states:
                ts["held"] = ticker in held_set
            if (
                (ticker in accepted or ticker not in due_tickers)
                and isinstance(row, dict)
                and self._existing_quote_valid_for_alerts(
                    row,
                    ts,
                    clock=clocks[ticker],
                    now=eval_now,
                    max_age_seconds=self._max_age_for(held=ticker in held_set),
                )
            ):
                row["currentSession"] = True
                row["validForAlerts"] = True
                valid_alert_tickers.add(ticker)
            elif isinstance(row, dict):
                row["currentSession"] = False
                row["validForAlerts"] = False

        state["snapshotRunId"] = manifest.run_id
        serialized_alerts, alert_error = self._evaluate_alerts(
            unique_items=unique_items,
            held_set=held_set,
            valid_alert_tickers=valid_alert_tickers,
            pins=pins,
            calendars=calendars,
            clocks=clocks,
            quotes=quotes,
            ticker_states=ticker_states,
            manifest=manifest,
            previous_alerts=previous_alerts,
            eval_now=eval_now,
            skip_tickers=unreadable_set,
            force=force,
        )
        state["alerts"] = serialized_alerts

        # Recompute open/closed lists in case an exchange closed right before alert triggering.
        open_tickers = [
            t
            for t in sorted(unique_items)
            if t in unreadable_set or clocks[t] is None or clocks[t].is_open
        ]
        closed_tickers = [t for t in sorted(unique_items) if t not in set(open_tickers)]
        open_set = set(open_tickers)
        open_held = [t for t in open_tickers if t in held_set]
        open_watchlist = [t for t in open_tickers if t not in held_set]
        due_open = [t for t in due_tickers if t in open_set]
        due_open_held = [t for t in due_open if t in held_set]
        due_open_watchlist = [t for t in due_open if t not in held_set]

        if (
            due_open_held
            and all(t in accepted and t in valid_alert_tickers for t in due_open_held)
            and all(
                ticker_states.get(t, {}).get("status") == "fresh" and t in valid_alert_tickers
                for t in open_held
            )
        ):
            state["heldUpdatedAt"] = max(
                completed_at.get(t, eval_now) for t in due_open_held
            ).isoformat()
        if (
            due_open_watchlist
            and all(t in accepted and t in valid_alert_tickers for t in due_open_watchlist)
            and all(
                ticker_states.get(t, {}).get("status") == "fresh" and t in valid_alert_tickers
                for t in open_watchlist
            )
        ):
            state["watchlistUpdatedAt"] = max(
                completed_at.get(t, eval_now) for t in due_open_watchlist
            ).isoformat()

        failed_open = [
            t
            for t in open_tickers
            if ticker_states.get(t, {}).get("status") in {"stale", "never_succeeded", "unknown"}
        ]
        fresh_open = [
            t
            for t in open_tickers
            if ticker_states.get(t, {}).get("status") == "fresh" and t in valid_alert_tickers
        ]
        failed_reasons: list[FreshnessReasonCode] = [
            ticker_states[t]["reason"]
            for t in failed_open
            if isinstance(ticker_states.get(t, {}).get("reason"), str)
        ]

        accepted_valid = [t for t in accepted if t in valid_alert_tickers]
        if alert_error:
            state["phase"] = "error"
            state["lastError"] = "alert_evaluation_failed"
        elif not open_tickers:
            state["phase"] = "paused"
            state["lastError"] = None
        elif failed_open and fresh_open:
            if accepted_valid:
                state["lastPartialSuccessAt"] = max(
                    completed_at.get(t, eval_now) for t in accepted_valid
                ).isoformat()
            state["phase"] = "partial"
            state["lastError"] = _error_summary(
                failed_reasons,
                partial=True,
                failed_count=len(failed_open),
                open_count=len(open_tickers),
            )
        elif failed_open:
            state["phase"] = "error"
            state["lastError"] = _error_summary(
                failed_reasons,
                partial=False,
                failed_count=len(failed_open),
                open_count=len(open_tickers),
            )
        else:
            if (
                due_open
                and accepted_valid
                and all(t in accepted and t in valid_alert_tickers for t in due_open)
            ):
                state["lastSuccessAt"] = max(
                    completed_at.get(t, eval_now) for t in due_open
                ).isoformat()
            state["phase"] = "idle"
            state["lastError"] = None

        state.update(
            {
                "quoteCount": len(valid_alert_tickers),
                "validQuoteCount": len(valid_alert_tickers),
                "retainedQuoteCount": len(quotes),
                "failedQuoteCount": len(failed_open),
                "closedQuoteCount": len(closed_tickers),
                "activeAlertCount": len(state["alerts"]),
            }
        )
        return self._commit_state(state, manifest)

    def status(self) -> JsonObject:
        state = self.live_store.load()
        state.setdefault("enabled", self.enabled)
        state.setdefault("heldIntervalSeconds", self.held_interval_seconds)
        state.setdefault(
            "watchlistIntervalSeconds",
            self.watchlist_interval_seconds,
        )
        state.setdefault("maxRetries", self.max_retries)
        state.setdefault("phase", "disabled" if not self.enabled else "starting")
        return state

    def _record_cycle_failure(self) -> None:
        now_iso = self._now().astimezone(UTC).isoformat()
        with self.live_store._commit_lock():
            state = self.live_store.load()
            state.update(
                {
                    "schemaVersion": 2,
                    "enabled": self.enabled,
                    "heldIntervalSeconds": self.held_interval_seconds,
                    "watchlistIntervalSeconds": self.watchlist_interval_seconds,
                    "maxRetries": self.max_retries,
                    "lastAttemptAt": now_iso,
                    "phase": "error",
                    "lastError": "alert_cycle_failed",
                }
            )
            self.live_store.save(state)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                LOGGER.exception("alert monitor cycle failed")
                try:
                    self._record_cycle_failure()
                except Exception:
                    LOGGER.warning(
                        "could not persist alert monitor cycle failure",
                        exc_info=True,
                    )
            self._wake.wait(30.0)
            self._wake.clear()

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="trading_max-alert-monitor",
            daemon=True,
        )
        self._thread.start()

    def close(self, *, timeout: float = 5) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
