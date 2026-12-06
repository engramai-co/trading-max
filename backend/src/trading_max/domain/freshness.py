"""Versioned per-source data freshness contracts and deterministic evaluator."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import Field

from .contracts import DomainModel

DATA_FRESHNESS_SCHEMA_VERSION: Literal[1] = 1
CLOCK_SKEW_TOLERANCE_SECONDS = 5.0

FreshnessTier = Literal["core", "optional"]
FreshnessScheduleKind = Literal["interval", "local_times", "exchange_session"]
FreshnessAvailability = Literal[
    "available",
    "not_yet_published",
    "missing",
    "missing_after_available",
    "error",
    "unknown",
]
FreshnessStatus = Literal[
    "disabled",
    "closed",
    "not_yet_published",
    "not_due",
    "fresh",
    "due",
    "partial",
    "stale",
    "never_succeeded",
]
ReportFreshnessStatus = Literal["ok", "partial", "degraded", "closed", "idle"]
FreshnessReasonCode = Literal[
    "disabled",
    "market_closed",
    "market_break",
    "holiday",
    "early_close",
    "outside_schedule_window",
    "not_yet_published",
    "not_yet_due",
    "awaiting_first_run",
    "due",
    "interval_missed",
    "never_succeeded",
    "partial_coverage",
    "empty_response",
    "stale_quote",
    "wrong_session_quote",
    "regressed_quote",
    "invalid_quote",
    "venue_conflict",
    "unknown_exchange",
    "http_404_previously_available",
    "http_404_never_available",
    "fetch_error",
    "snapshot_missing",
    "artifact_missing",
    "artifact_unreadable",
    "retries_exhausted",
    "clock_skew_future",
    "settlement_incomplete",
    "rate_limited",
]


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse a timezone-aware ISO-8601 timestamp or datetime into UTC."""

    if isinstance(value, datetime):
        if value.utcoffset() is None:
            return None
        return value.astimezone(UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) <= 10:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def publisher_local_date(now: datetime, timezone: str | None = None) -> date:
    """Resolve ``now`` to the publisher's local calendar date (UTC when unspecified)."""

    utc = _as_utc(now)
    if not timezone:
        return utc.date()
    return utc.astimezone(ZoneInfo(timezone)).date()


def publish_period_start_utc(period_start: date, timezone: str | None = None) -> datetime:
    """Convert the start of a publisher's local release date into UTC."""

    zone = ZoneInfo(timezone) if timezone else UTC
    return datetime.combine(period_start, time(0, 0), tzinfo=zone).astimezone(UTC)


def _dedupe_reasons(reasons: Iterable[FreshnessReasonCode | None]) -> list[FreshnessReasonCode]:
    ordered: list[FreshnessReasonCode] = []
    seen: set[FreshnessReasonCode] = set()
    for reason in reasons:
        if reason is not None and reason not in seen:
            seen.add(reason)
            ordered.append(reason)
    return ordered


def _parse_clock(value: str) -> time:
    hour_text, minute_text = value.split(":", 1)
    return time(hour=int(hour_text), minute=int(minute_text))


def _local_slot_utc(day: date, clock: time, zone: ZoneInfo) -> datetime:
    """Convert a local scheduled wall-clock time to its canonical UTC instant.

    Uses ``fold=0`` so ambiguous fall-back times fire once at their first
    occurrence, and spring-forward gap times advance past the transition.
    """

    return datetime.combine(day, clock.replace(fold=0), tzinfo=zone).astimezone(UTC)


def next_local_slot(
    after: datetime,
    timezone: str,
    local_times: Sequence[str],
    *,
    weekdays: Sequence[int] = (1, 2, 3, 4, 5, 6, 7),
) -> datetime | None:
    """Return the earliest scheduled UTC instant strictly after ``after``."""

    if not local_times:
        return None
    zone = ZoneInfo(timezone)
    allowed = set(weekdays) if weekdays else {1, 2, 3, 4, 5, 6, 7}
    clocks = tuple(sorted(_parse_clock(item) for item in local_times))
    after_utc = _as_utc(after)
    base_day = after_utc.astimezone(zone).date()
    candidates: list[datetime] = []
    for offset in range(-1, 15):
        day = base_day + timedelta(days=offset)
        if day.isoweekday() not in allowed:
            continue
        for clock in clocks:
            slot_utc = _local_slot_utc(day, clock, zone)
            if slot_utc > after_utc:
                candidates.append(slot_utc)
        if candidates and offset >= 1:
            break
    return min(candidates) if candidates else None


def latest_due_local_slot(
    now: datetime,
    timezone: str,
    local_times: Sequence[str],
    *,
    weekdays: Sequence[int] = (1, 2, 3, 4, 5, 6, 7),
) -> datetime | None:
    """Return the latest scheduled UTC instant at or before ``now``."""

    if not local_times:
        return None
    zone = ZoneInfo(timezone)
    allowed = set(weekdays) if weekdays else {1, 2, 3, 4, 5, 6, 7}
    clocks = tuple(sorted(_parse_clock(item) for item in local_times))
    now_utc = _as_utc(now)
    base_day = now_utc.astimezone(zone).date()
    candidates: list[datetime] = []
    for offset in range(1, -15, -1):
        day = base_day + timedelta(days=offset)
        if day.isoweekday() not in allowed:
            continue
        for clock in clocks:
            slot_utc = _local_slot_utc(day, clock, zone)
            if slot_utc <= now_utc:
                candidates.append(slot_utc)
        if candidates and offset <= -1:
            break
    return max(candidates) if candidates else None


def max_local_slot_gap_seconds(
    now: datetime,
    timezone: str,
    local_times: Sequence[str],
    *,
    weekdays: Sequence[int] = (1, 2, 3, 4, 5, 6, 7),
) -> int:
    """Largest interval in seconds between adjacent local schedule slots around ``now``."""

    if not local_times:
        return 86400
    zone = ZoneInfo(timezone)
    allowed = set(weekdays) if weekdays else {1, 2, 3, 4, 5, 6, 7}
    clocks = tuple(sorted(_parse_clock(item) for item in local_times))
    base_day = _as_utc(now).astimezone(zone).date()
    slots: list[datetime] = []
    for offset in range(-7, 9):
        day = base_day + timedelta(days=offset)
        if day.isoweekday() not in allowed:
            continue
        for clock in clocks:
            slots.append(_local_slot_utc(day, clock, zone))
    slots.sort()
    if len(slots) < 2:
        return 86400
    return max(
        1,
        max(int((right - left).total_seconds()) for left, right in pairwise(slots)),
    )


def in_local_window(
    now: datetime,
    timezone: str,
    window_start: str,
    window_end: str,
    weekdays: Sequence[int],
) -> bool:
    """Whether ``now`` falls inside a local weekday/clock schedule window."""

    zone = ZoneInfo(timezone)
    local = _as_utc(now).astimezone(zone)
    allowed = set(weekdays) if weekdays else {1, 2, 3, 4, 5, 6, 7}
    if local.isoweekday() not in allowed:
        return False
    start = _parse_clock(window_start)
    end = _parse_clock(window_end)
    if start == end == time(0, 0):
        return True
    return start <= local.time() < end


def next_local_window_open(
    now: datetime,
    timezone: str,
    window_start: str,
    weekdays: Sequence[int],
) -> datetime | None:
    """Next UTC timestamp when a local window opens after ``now``."""

    zone = ZoneInfo(timezone)
    now_utc = _as_utc(now)
    local = now_utc.astimezone(zone)
    allowed = set(weekdays) if weekdays else {1, 2, 3, 4, 5, 6, 7}
    start = _parse_clock(window_start)
    for offset in range(0, 15):
        day = local.date() + timedelta(days=offset)
        if day.isoweekday() not in allowed:
            continue
        candidate = _local_slot_utc(day, start, zone)
        if candidate > now_utc:
            return candidate
    return None


class ExchangeSessionWindow(DomainModel):
    """One scheduled regular exchange trading session in UTC."""

    calendar: str
    session_date: str
    open_at: datetime
    close_at: datetime
    break_start: datetime | None = None
    break_end: datetime | None = None
    early_close: bool = False

    def in_break(self, now: datetime) -> bool:
        utc = _as_utc(now)
        return (
            self.break_start is not None
            and self.break_end is not None
            and _as_utc(self.break_start) <= utc < _as_utc(self.break_end)
        )

    def is_open(self, now: datetime) -> bool:
        utc = _as_utc(now)
        return _as_utc(self.open_at) <= utc < _as_utc(self.close_at) and not self.in_break(utc)

    def contains_observation(
        self,
        observed_at: datetime,
        *,
        close_grace_seconds: int = 0,
    ) -> bool:
        utc = _as_utc(observed_at)
        close_limit = _as_utc(self.close_at) + timedelta(seconds=max(0, close_grace_seconds))
        return _as_utc(self.open_at) <= utc <= close_limit and not self.in_break(utc)


class MarketClockState(DomainModel):
    """Exchange trading state resolved at a single UTC instant."""

    calendar: str
    is_open: bool
    coverage_known: bool = True
    in_break: bool = False
    is_holiday: bool = False
    is_early_close: bool = False
    current_session: ExchangeSessionWindow | None = None
    latest_session: ExchangeSessionWindow | None = None
    next_session: ExchangeSessionWindow | None = None


class SessionCalendarProvider(Protocol):
    """Calendar abstraction supporting both ``exchange_calendars`` and synthetic calendars."""

    def sessions(
        self,
        calendar: str,
        start: date,
        end: date,
    ) -> tuple[ExchangeSessionWindow, ...]: ...

    def timezone(self, calendar: str) -> str | None: ...


class StaticSessionCalendarProvider:
    """In-memory synthetic calendar provider for deterministic tests."""

    def __init__(
        self,
        sessions_by_calendar: dict[str, Sequence[ExchangeSessionWindow]],
        *,
        timezones: dict[str, str] | None = None,
        bounds: dict[str, tuple[date | None, date | None] | None] | None = None,
    ) -> None:
        self._sessions = {
            name: tuple(sorted(items, key=lambda item: item.open_at))
            for name, items in sessions_by_calendar.items()
        }
        self._timezones = dict(timezones or {})
        self._bounds = dict(bounds) if bounds is not None else None

    def sessions(
        self,
        calendar: str,
        start: date,
        end: date,
    ) -> tuple[ExchangeSessionWindow, ...]:
        start_iso = start.isoformat()
        end_iso = end.isoformat()
        return tuple(
            item
            for item in self._sessions.get(calendar, ())
            if start_iso <= item.session_date <= end_iso
        )

    def coverage_bounds(self, calendar: str) -> tuple[date | None, date | None] | None:
        if self._bounds is None:
            return (None, None)
        return self._bounds.get(calendar)

    def timezone(self, calendar: str) -> str | None:
        return self._timezones.get(calendar, "UTC")


def classify_market_clock(
    calendar: str,
    now: datetime,
    provider: SessionCalendarProvider,
) -> MarketClockState:
    """Classify an exchange as open, in break, holiday, early close, or closed.

    When ``provider`` reports ``coverage_bounds`` and ``now``'s exchange-local
    date lies outside published coverage (or the calendar is unknown), returns
    ``coverage_known=False`` with ``is_holiday=False`` and ``is_open=False``.
    """

    utc = _as_utc(now)
    tz_name = provider.timezone(calendar)
    zone = ZoneInfo(tz_name) if tz_name else UTC
    local_day = utc.astimezone(zone).date()
    bounds_fn = getattr(provider, "coverage_bounds", None)
    if callable(bounds_fn):
        bounds = bounds_fn(calendar)
        if (
            bounds is None
            or (bounds[0] is not None and local_day < bounds[0])
            or (bounds[1] is not None and local_day > bounds[1])
        ):
            return MarketClockState(
                calendar=calendar,
                is_open=False,
                coverage_known=False,
            )
    windows = provider.sessions(
        calendar,
        (utc - timedelta(days=14)).date(),
        (utc + timedelta(days=14)).date(),
    )
    current = next(
        (item for item in windows if _as_utc(item.open_at) <= utc < _as_utc(item.close_at)),
        None,
    )
    in_midday_break = current.in_break(utc) if current is not None else False
    started = [item for item in windows if _as_utc(item.open_at) <= utc]
    upcoming = [item for item in windows if _as_utc(item.open_at) > utc]
    today_session = next(
        (item for item in windows if item.session_date == local_day.isoformat()),
        None,
    )
    is_holiday = local_day.weekday() < 5 and today_session is None
    is_early_close = bool(today_session is not None and today_session.early_close)
    return MarketClockState(
        calendar=calendar,
        is_open=current is not None and not in_midday_break,
        coverage_known=True,
        in_break=in_midday_break,
        is_holiday=is_holiday,
        is_early_close=is_early_close,
        current_session=current,
        latest_session=started[-1] if started else None,
        next_session=upcoming[0] if upcoming else None,
    )


class SourceFreshnessSpec(DomainModel):
    """Declared freshness contract for one backend data source."""

    source_id: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    tier: FreshnessTier = "optional"
    enabled: bool = True
    schedule_kind: FreshnessScheduleKind = "interval"
    expected_interval_seconds: int = Field(ge=1)
    grace_seconds: int = Field(default=0, ge=0)
    cache_interval_seconds: int | None = Field(default=None, ge=1)
    timezone: str | None = None
    local_times: list[str] = Field(default_factory=list)
    window_start: str | None = None
    window_end: str | None = None
    weekdays: list[int] = Field(default_factory=list)
    calendar: str | None = None
    market_hours_only: bool = False


@dataclass(frozen=True, slots=True)
class SourceLineObservation:
    """Observed state for a single line/partition belonging to a source."""

    key: str
    public: bool = False
    publisher: str | None = None
    calendar: str | None = None
    expected_interval_seconds: int | None = None
    grace_seconds: int | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    data_as_of: datetime | None = None
    ever_succeeded: bool = False
    availability: FreshnessAvailability = "unknown"
    http_status: int | None = None
    publish_period_start: date | None = None
    publish_timezone: str | None = None
    empty_response: bool = False
    error_reason: FreshnessReasonCode | None = None
    retries_exhausted: bool = False
    market_clock: MarketClockState | None = None
    require_current_session: bool = False
    require_settled_session: bool = False
    settled_session_date: str | None = None
    settled_complete: bool = False
    settle_after_seconds: int = 0
    settle_window_seconds: int = 0
    open_grace_seconds: int = 0
    first_due_at: datetime | None = None


class SourceLineFreshness(DomainModel):
    """Typed freshness evaluation for one partition/line of a source."""

    key: str
    public: bool = False
    publisher: str | None = None
    calendar: str | None = None
    status: FreshnessStatus
    availability: FreshnessAvailability = "unknown"
    http_status: int | None = None
    expected_interval_seconds: int = Field(ge=1)
    grace_seconds: int = Field(default=0, ge=0)
    due: bool = False
    not_yet_due: bool = False
    never_succeeded: bool = False
    stale: bool = False
    closed: bool = False
    not_yet_published: bool = False
    failed: bool = False
    ever_succeeded: bool = False
    market_open: bool | None = None
    session_date: str | None = None
    early_close: bool | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    data_as_of: datetime | None = None
    age_seconds: float | None = None
    clock_skew_seconds: float | None = None
    due_at: datetime | None = None
    deadline_at: datetime | None = None
    publish_period_start: str | None = None
    retries_exhausted: bool = False
    reason_codes: list[FreshnessReasonCode] = Field(default_factory=list)


class FreshnessCounts(DomainModel):
    """Per-line counts so one healthy line never hides failing ones."""

    expected: int = Field(default=0, ge=0)
    succeeded: int = Field(default=0, ge=0)
    fresh: int = Field(default=0, ge=0)
    due: int = Field(default=0, ge=0)
    not_yet_due: int = Field(default=0, ge=0)
    never_succeeded: int = Field(default=0, ge=0)
    stale: int = Field(default=0, ge=0)
    closed: int = Field(default=0, ge=0)
    not_yet_published: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    empty: int = Field(default=0, ge=0)
    missing_after_available: int = Field(default=0, ge=0)


class SourceFreshness(DomainModel):
    """Typed per-source freshness evaluation consumed by MON-1 and health details."""

    source_id: str
    channel: str
    tier: FreshnessTier
    enabled: bool
    schedule_kind: FreshnessScheduleKind
    expected_interval_seconds: int = Field(ge=1)
    grace_seconds: int = Field(default=0, ge=0)
    cache_interval_seconds: int | None = None
    timezone: str | None = None
    calendar: str | None = None
    status: FreshnessStatus
    due: bool = False
    not_yet_due: bool = False
    never_succeeded: bool = False
    partially_succeeded: bool = False
    stale: bool = False
    closed: bool = False
    not_yet_published: bool = False
    failed: bool = False
    market_open: bool | None = None
    coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    counts: FreshnessCounts = Field(default_factory=FreshnessCounts)
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    oldest_success_at: datetime | None = None
    newest_success_at: datetime | None = None
    age_seconds: float | None = None
    due_at: datetime | None = None
    deadline_at: datetime | None = None
    reason_codes: list[FreshnessReasonCode] = Field(default_factory=list)
    lines_redacted: bool = False
    lines: list[SourceLineFreshness] = Field(default_factory=list)

    def redacted(self) -> SourceFreshness:
        """Drop private line keys (such as holding or watchlist symbols) while keeping counts."""

        public_lines = [line for line in self.lines if line.public]
        dropped = len(public_lines) != len(self.lines)
        if not dropped:
            return self
        return self.model_copy(update={"lines": public_lines, "lines_redacted": True})


class DataFreshnessSummary(DomainModel):
    """Aggregate source-level counts across all registered sources."""

    total: int = Field(default=0, ge=0)
    enabled: int = Field(default=0, ge=0)
    disabled: int = Field(default=0, ge=0)
    fresh: int = Field(default=0, ge=0)
    not_due: int = Field(default=0, ge=0)
    due: int = Field(default=0, ge=0)
    partial: int = Field(default=0, ge=0)
    stale: int = Field(default=0, ge=0)
    never_succeeded: int = Field(default=0, ge=0)
    closed: int = Field(default=0, ge=0)
    not_yet_published: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    core_failed: int = Field(default=0, ge=0)
    optional_failed: int = Field(default=0, ge=0)


class DataFreshnessReport(DomainModel):
    """Versioned freshness snapshot independent of which channel published last."""

    schema_version: Literal[1] = DATA_FRESHNESS_SCHEMA_VERSION
    evaluated_at: datetime
    snapshot_run_id: str | None = None
    snapshot_created_at: datetime | None = None
    status: ReportFreshnessStatus
    summary: DataFreshnessSummary
    sources: list[SourceFreshness] = Field(default_factory=list)

    def redacted(self) -> DataFreshnessReport:
        """Return a pre-login-safe copy containing no private ticker or account keys."""

        return self.model_copy(update={"sources": [source.redacted() for source in self.sources]})


def _age_and_skew(
    now_utc: datetime,
    timestamp: datetime | None,
) -> tuple[float | None, float | None]:
    if timestamp is None:
        return None, None
    raw = (now_utc - _as_utc(timestamp)).total_seconds()
    if raw < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return 0.0, round(-raw, 3)
    return round(max(0.0, raw), 3), None


def _closed_reasons(clock: MarketClockState) -> list[FreshnessReasonCode]:
    if clock.in_break:
        return ["market_break"]
    if clock.is_holiday:
        return ["holiday", "market_closed"]
    if clock.is_early_close:
        return ["early_close", "market_closed"]
    return ["market_closed"]


def _failure_reasons(
    line: SourceLineObservation,
    *,
    ever_succeeded: bool,
) -> list[FreshnessReasonCode]:
    reasons: list[FreshnessReasonCode | None] = []
    if line.availability == "missing_after_available" or (
        line.http_status == 404 and ever_succeeded
    ):
        reasons.append("http_404_previously_available")
    elif line.http_status == 404 and not ever_succeeded:
        reasons.append("http_404_never_available")
    if line.empty_response:
        reasons.append("empty_response")
    if line.error_reason is not None:
        reasons.append(line.error_reason)
    elif line.availability == "error":
        reasons.append("fetch_error")
    if line.retries_exhausted:
        reasons.append("retries_exhausted")
    return _dedupe_reasons(reasons)


def evaluate_line_freshness(
    spec: SourceFreshnessSpec,
    line: SourceLineObservation,
    now: datetime,
) -> SourceLineFreshness:
    """Evaluate one source line against its interval, schedule, calendar, and availability."""

    now_utc = _as_utc(now)
    interval = line.expected_interval_seconds or spec.expected_interval_seconds
    grace = line.grace_seconds if line.grace_seconds is not None else spec.grace_seconds
    last_attempt = _as_utc(line.last_attempt_at) if line.last_attempt_at else None
    last_success = _as_utc(line.last_success_at) if line.last_success_at else None
    data_as_of = _as_utc(line.data_as_of) if line.data_as_of else None
    ever_succeeded = line.ever_succeeded or last_success is not None
    age_seconds, clock_skew = _age_and_skew(now_utc, last_success)
    skew_reason: FreshnessReasonCode | None = (
        "clock_skew_future" if clock_skew is not None else None
    )
    raw_clock = line.market_clock
    clock_unknown = raw_clock is not None and not raw_clock.coverage_known
    clock = raw_clock if (raw_clock is not None and raw_clock.coverage_known) else None
    session_ref = clock.current_session or clock.latest_session if clock is not None else None
    availability: FreshnessAvailability = line.availability
    if line.http_status == 404 and ever_succeeded:
        availability = "missing_after_available"
    elif availability == "unknown" and last_success is not None:
        availability = "available"

    base: dict[str, Any] = {
        "key": line.key,
        "public": line.public,
        "publisher": line.publisher,
        "calendar": line.calendar
        or (raw_clock.calendar if raw_clock is not None else spec.calendar),
        "availability": availability,
        "http_status": line.http_status,
        "expected_interval_seconds": interval,
        "grace_seconds": grace,
        "ever_succeeded": ever_succeeded,
        "market_open": clock.is_open if clock is not None else None,
        "session_date": session_ref.session_date if session_ref is not None else None,
        "early_close": clock.is_early_close if clock is not None else None,
        "last_attempt_at": last_attempt,
        "last_success_at": last_success,
        "data_as_of": data_as_of,
        "age_seconds": age_seconds,
        "clock_skew_seconds": clock_skew,
        "publish_period_start": (
            line.publish_period_start.isoformat() if line.publish_period_start else None
        ),
        "retries_exhausted": line.retries_exhausted,
    }

    if not spec.enabled:
        return SourceLineFreshness(**base, status="disabled", reason_codes=["disabled"])

    # Distinguish a not-yet-published future-period resource from a 404 regression
    # on a page that was previously available or whose period has already started.
    if availability == "not_yet_published" and not ever_succeeded:
        local_today = publisher_local_date(now_utc, line.publish_timezone)
        due_at = (
            publish_period_start_utc(line.publish_period_start, line.publish_timezone)
            if line.publish_period_start is not None
            else None
        )
        if line.publish_period_start is None or local_today < line.publish_period_start:
            return SourceLineFreshness(
                **base,
                status="not_yet_published",
                not_yet_due=True,
                not_yet_published=True,
                due_at=due_at,
                reason_codes=["not_yet_published"],
            )
        base["availability"] = "missing"
        availability = "missing"
        return SourceLineFreshness(
            **base,
            status="never_succeeded",
            due=True,
            never_succeeded=True,
            failed=True,
            due_at=due_at,
            deadline_at=due_at + timedelta(seconds=grace) if due_at is not None else None,
            reason_codes=_dedupe_reasons(
                [
                    "http_404_never_available" if line.http_status == 404 else None,
                    "never_succeeded",
                ]
            ),
        )

    # Exchange-calendar gate: closed markets (weekends, holidays, after early close,
    # pre-open, midday breaks) never count as stale.
    if clock is not None and not clock.is_open:
        in_settlement = False
        if (
            line.require_settled_session
            and clock.latest_session is not None
            and line.settle_window_seconds > 0
        ):
            settle_start = _as_utc(clock.latest_session.close_at) + timedelta(
                seconds=line.settle_after_seconds
            )
            settle_end = settle_start + timedelta(seconds=line.settle_window_seconds)
            already_settled = (
                line.settled_session_date == clock.latest_session.session_date
                and line.settled_complete
            )
            if settle_start <= now_utc <= settle_end and not already_settled:
                in_settlement = True
                deadline = settle_start + timedelta(seconds=interval + grace)
                explicit_failures = _failure_reasons(line, ever_succeeded=ever_succeeded)
                if explicit_failures or now_utc > deadline:
                    return SourceLineFreshness(
                        **base,
                        status="stale" if last_success is not None else "never_succeeded",
                        due=True,
                        stale=last_success is not None,
                        never_succeeded=last_success is None,
                        failed=True,
                        due_at=settle_start,
                        deadline_at=deadline,
                        reason_codes=_dedupe_reasons(
                            [
                                "settlement_incomplete",
                                *explicit_failures,
                                "interval_missed" if now_utc > deadline else None,
                                "never_succeeded" if last_success is None else None,
                                skew_reason,
                            ]
                        ),
                    )
                return SourceLineFreshness(
                    **base,
                    status="due",
                    due=True,
                    due_at=settle_start,
                    deadline_at=deadline,
                    reason_codes=_dedupe_reasons(["due", skew_reason]),
                )
        if not in_settlement:
            next_due: datetime | None = None
            if clock.in_break and clock.current_session and clock.current_session.break_end:
                next_due = _as_utc(clock.current_session.break_end)
            elif clock.next_session is not None:
                next_due = _as_utc(clock.next_session.open_at)
            return SourceLineFreshness(
                **base,
                status="closed",
                not_yet_due=True,
                closed=True,
                due_at=next_due,
                reason_codes=_dedupe_reasons([*_closed_reasons(clock), skew_reason]),
            )

    # Configured local-clock schedule window (non-exchange-calendar interval sources).
    if (
        spec.schedule_kind == "interval"
        and spec.window_start is not None
        and spec.window_end is not None
        and spec.timezone is not None
        and not in_local_window(
            now_utc,
            spec.timezone,
            spec.window_start,
            spec.window_end,
            spec.weekdays,
        )
    ):
        return SourceLineFreshness(
            **base,
            status="closed",
            not_yet_due=True,
            closed=True,
            due_at=next_local_window_open(now_utc, spec.timezone, spec.window_start, spec.weekdays),
            reason_codes=_dedupe_reasons(["outside_schedule_window", skew_reason]),
        )

    explicit_failures = _failure_reasons(line, ever_succeeded=ever_succeeded)
    if clock_unknown and "unknown_exchange" not in explicit_failures:
        explicit_failures = _dedupe_reasons([*explicit_failures, "unknown_exchange"])

    # Opening grace right after the exchange bell (when no failure occurred yet).
    if (
        clock is not None
        and clock.is_open
        and clock.current_session is not None
        and line.open_grace_seconds > 0
        and not explicit_failures
    ):
        grace_until = _as_utc(clock.current_session.open_at) + timedelta(
            seconds=line.open_grace_seconds
        )
        observed_ref = data_as_of or last_success
        if now_utc < grace_until and (
            observed_ref is None or observed_ref < _as_utc(clock.current_session.open_at)
        ):
            return SourceLineFreshness(
                **base,
                status="not_due",
                not_yet_due=True,
                due_at=grace_until,
                deadline_at=grace_until + timedelta(seconds=grace),
                reason_codes=_dedupe_reasons(["not_yet_due", skew_reason]),
            )

    # Previously available resource now returning HTTP 404 is always a failure.
    if availability == "missing_after_available":
        return SourceLineFreshness(
            **base,
            status="stale",
            due=True,
            stale=True,
            failed=True,
            due_at=last_attempt or now_utc,
            deadline_at=last_attempt or now_utc,
            reason_codes=_dedupe_reasons([*explicit_failures, skew_reason]),
        )

    # Never succeeded.
    if last_success is None:
        first_due = _as_utc(line.first_due_at) if line.first_due_at else None
        if (
            not explicit_failures
            and last_attempt is None
            and first_due is not None
            and now_utc < first_due
        ):
            return SourceLineFreshness(
                **base,
                status="not_due",
                not_yet_due=True,
                never_succeeded=True,
                due_at=first_due,
                deadline_at=first_due + timedelta(seconds=grace),
                reason_codes=["awaiting_first_run", "not_yet_due"],
            )
        return SourceLineFreshness(
            **base,
            status="never_succeeded",
            due=True,
            never_succeeded=True,
            failed=True,
            due_at=first_due or last_attempt or now_utc,
            deadline_at=(first_due or last_attempt or now_utc) + timedelta(seconds=grace),
            reason_codes=_dedupe_reasons([*explicit_failures, "never_succeeded"]),
        )

    # Compute due_at and deadline_at from the last successful observation.
    current_session = clock.current_session if (clock is not None and clock.is_open) else None
    prior_session_only = False
    if spec.schedule_kind == "local_times" and spec.timezone and spec.local_times:
        weekdays = spec.weekdays or [1, 2, 3, 4, 5, 6, 7]
        anchor = last_success
        if spec.cache_interval_seconds is not None:
            anchor = last_success + timedelta(seconds=spec.cache_interval_seconds - 1)
        due_at = next_local_slot(anchor, spec.timezone, spec.local_times, weekdays=weekdays)
        if due_at is None:
            due_at = last_success + timedelta(seconds=interval)
        deadline_at = due_at + timedelta(seconds=grace)
    elif current_session is not None:
        session_open = _as_utc(current_session.open_at)
        observed_ref = data_as_of or last_success
        if last_success < session_open or (
            line.require_current_session and observed_ref < session_open
        ):
            prior_session_only = True
            due_at = session_open
            deadline_at = session_open + timedelta(seconds=interval + grace)
        else:
            due_at = last_success + timedelta(seconds=interval)
            deadline_at = due_at + timedelta(seconds=grace)
    else:
        due_at = last_success + timedelta(seconds=interval)
        deadline_at = due_at + timedelta(seconds=grace)

    # An explicit failure on the latest attempt after last_success counts as stale/failed.
    if explicit_failures and (last_attempt is None or last_attempt >= last_success):
        missed = now_utc > deadline_at
        return SourceLineFreshness(
            **base,
            status="stale",
            due=True,
            stale=True,
            failed=True,
            due_at=due_at,
            deadline_at=deadline_at,
            reason_codes=_dedupe_reasons(
                [
                    *explicit_failures,
                    "interval_missed" if missed else None,
                    skew_reason,
                ]
            ),
        )

    if prior_session_only:
        if now_utc <= deadline_at:
            return SourceLineFreshness(
                **base,
                status="due",
                due=True,
                due_at=due_at,
                deadline_at=deadline_at,
                reason_codes=_dedupe_reasons(["due", skew_reason]),
            )
        return SourceLineFreshness(
            **base,
            status="stale",
            due=True,
            stale=True,
            failed=True,
            due_at=due_at,
            deadline_at=deadline_at,
            reason_codes=_dedupe_reasons(["interval_missed", skew_reason]),
        )

    if now_utc < due_at:
        return SourceLineFreshness(
            **base,
            status="fresh",
            not_yet_due=True,
            due_at=due_at,
            deadline_at=deadline_at,
            reason_codes=_dedupe_reasons([skew_reason]),
        )
    if now_utc <= deadline_at:
        return SourceLineFreshness(
            **base,
            status="due",
            due=True,
            due_at=due_at,
            deadline_at=deadline_at,
            reason_codes=_dedupe_reasons(["due", skew_reason]),
        )
    return SourceLineFreshness(
        **base,
        status="stale",
        due=True,
        stale=True,
        failed=True,
        due_at=due_at,
        deadline_at=deadline_at,
        reason_codes=_dedupe_reasons(["interval_missed", skew_reason]),
    )


def evaluate_source_freshness(
    spec: SourceFreshnessSpec,
    lines: Sequence[SourceLineObservation],
    now: datetime,
) -> SourceFreshness:
    """Aggregate line freshness into one source record without masking failures."""

    now_utc = _as_utc(now)
    common: dict[str, Any] = {
        "source_id": spec.source_id,
        "channel": spec.channel,
        "tier": spec.tier,
        "enabled": spec.enabled,
        "schedule_kind": spec.schedule_kind,
        "expected_interval_seconds": spec.expected_interval_seconds,
        "grace_seconds": spec.grace_seconds,
        "cache_interval_seconds": spec.cache_interval_seconds,
        "timezone": spec.timezone,
        "calendar": spec.calendar,
    }
    if not spec.enabled:
        return SourceFreshness(
            **common,
            status="disabled",
            reason_codes=["disabled"],
        )

    evaluated = [evaluate_line_freshness(spec, line, now_utc) for line in lines]
    counts = FreshnessCounts(
        expected=len(evaluated),
        succeeded=sum(1 for item in evaluated if item.last_success_at is not None),
        fresh=sum(1 for item in evaluated if item.status == "fresh"),
        due=sum(1 for item in evaluated if item.due),
        not_yet_due=sum(1 for item in evaluated if item.not_yet_due),
        never_succeeded=sum(1 for item in evaluated if item.status == "never_succeeded"),
        stale=sum(1 for item in evaluated if item.status == "stale"),
        closed=sum(1 for item in evaluated if item.status == "closed"),
        not_yet_published=sum(1 for item in evaluated if item.status == "not_yet_published"),
        failed=sum(1 for item in evaluated if item.failed),
        empty=sum(1 for item in evaluated if "empty_response" in item.reason_codes),
        missing_after_available=sum(
            1 for item in evaluated if item.availability == "missing_after_available"
        ),
    )

    attempts = [item.last_attempt_at for item in evaluated if item.last_attempt_at is not None]
    successes = [item.last_success_at for item in evaluated if item.last_success_at is not None]
    last_attempt_at = max(attempts) if attempts else None
    oldest_success_at = min(successes) if successes else None
    newest_success_at = max(successes) if successes else None
    market_flags = [item.market_open for item in evaluated if item.market_open is not None]
    market_open = any(market_flags) if market_flags else None

    active = [
        item for item in evaluated if item.status not in {"closed", "not_yet_published", "disabled"}
    ]
    good_active = [
        item
        for item in active
        if item.status in {"fresh", "due"} and not item.failed and item.last_success_at is not None
    ]
    failed_active = [item for item in active if item.failed]
    coverage_ratio = round(len(good_active) / len(active), 4) if active else None

    # Whole-source last_success_at requires every active line to have succeeded.
    # A single succeeding line never hides a never-succeeded peer.
    if active:
        active_successes = [item.last_success_at for item in active]
        last_success_at = (
            min(ts for ts in active_successes if ts is not None)
            if all(ts is not None for ts in active_successes)
            else None
        )
        due_candidates = [item.due_at for item in active if item.due_at is not None]
        deadline_candidates = [item.deadline_at for item in active if item.deadline_at is not None]
    else:
        closed_successes = [item.last_success_at for item in evaluated if item.status == "closed"]
        last_success_at = (
            min(ts for ts in closed_successes if ts is not None)
            if closed_successes and all(ts is not None for ts in closed_successes)
            else None
        )
        due_candidates = [item.due_at for item in evaluated if item.due_at is not None]
        deadline_candidates = [
            item.deadline_at for item in evaluated if item.deadline_at is not None
        ]

    due_at = min(due_candidates) if due_candidates else None
    deadline_at = min(deadline_candidates) if deadline_candidates else None
    age_seconds, _ = _age_and_skew(now_utc, last_success_at)
    has_closed = counts.closed > 0
    has_unpublished = counts.not_yet_published > 0

    status: FreshnessStatus
    due = counts.due > 0
    not_yet_due = counts.not_yet_due > 0
    never_succeeded = counts.never_succeeded > 0
    partially_succeeded = False
    stale = counts.stale > 0
    failed = False
    reasons: list[FreshnessReasonCode] = []

    if counts.expected == 0:
        status = "not_due"
        not_yet_due = True
        due = False
        reasons = ["not_yet_due"]
    elif not active:
        if has_closed and not has_unpublished:
            status = "closed"
        elif has_unpublished and not has_closed:
            status = "not_yet_published"
        else:
            status = "closed"
        not_yet_due = True
        due = False
        reasons = _dedupe_reasons(code for item in evaluated for code in item.reason_codes)
    elif failed_active and good_active:
        status = "partial"
        partially_succeeded = True
        failed = True
        reasons = _dedupe_reasons(
            ["partial_coverage", *(code for item in failed_active for code in item.reason_codes)]
        )
    elif failed_active:
        failed = True
        status = "stale" if counts.stale > 0 else "never_succeeded"
        reasons = _dedupe_reasons(code for item in failed_active for code in item.reason_codes)
    elif any(item.status == "due" for item in active):
        status = "due"
        reasons = _dedupe_reasons(code for item in active for code in item.reason_codes)
    elif any(item.status == "not_due" for item in active):
        status = "not_due"
        never_succeeded = any(item.never_succeeded for item in active)
        reasons = _dedupe_reasons(code for item in active for code in item.reason_codes)
    else:
        status = "fresh"
        reasons = _dedupe_reasons(
            code
            for item in evaluated
            for code in item.reason_codes
            if code in {"clock_skew_future", "not_yet_published"}
        )

    return SourceFreshness(
        **common,
        status=status,
        due=due,
        not_yet_due=not_yet_due,
        never_succeeded=never_succeeded,
        partially_succeeded=partially_succeeded,
        stale=stale,
        closed=has_closed,
        not_yet_published=has_unpublished,
        failed=failed,
        market_open=market_open,
        coverage_ratio=coverage_ratio,
        counts=counts,
        last_attempt_at=last_attempt_at,
        last_success_at=last_success_at,
        oldest_success_at=oldest_success_at,
        newest_success_at=newest_success_at,
        age_seconds=age_seconds,
        due_at=due_at,
        deadline_at=deadline_at,
        reason_codes=reasons,
        lines=evaluated,
    )


def build_freshness_report(
    sources: Sequence[SourceFreshness],
    *,
    now: datetime,
    snapshot_run_id: str | None = None,
    snapshot_created_at: datetime | None = None,
) -> DataFreshnessReport:
    """Assemble a versioned report across all evaluated sources."""

    source_list = list(sources)
    enabled = [item for item in source_list if item.enabled]
    summary = DataFreshnessSummary(
        total=len(source_list),
        enabled=len(enabled),
        disabled=len(source_list) - len(enabled),
        fresh=sum(1 for item in enabled if item.status == "fresh"),
        not_due=sum(1 for item in enabled if item.status == "not_due"),
        due=sum(1 for item in enabled if item.status == "due"),
        partial=sum(1 for item in enabled if item.status == "partial"),
        stale=sum(1 for item in enabled if item.status == "stale"),
        never_succeeded=sum(1 for item in enabled if item.status == "never_succeeded"),
        closed=sum(1 for item in enabled if item.status == "closed"),
        not_yet_published=sum(1 for item in enabled if item.status == "not_yet_published"),
        failed=sum(1 for item in enabled if item.failed),
        core_failed=sum(1 for item in enabled if item.failed and item.tier == "core"),
        optional_failed=sum(1 for item in enabled if item.failed and item.tier == "optional"),
    )
    if not enabled:
        report_status: ReportFreshnessStatus = "idle"
    elif summary.core_failed > 0 or summary.stale > 0 or summary.never_succeeded > 0:
        report_status = "degraded"
    elif summary.partial > 0:
        report_status = "partial"
    elif summary.closed + summary.not_yet_published == summary.enabled:
        report_status = "closed"
    else:
        report_status = "ok"
    return DataFreshnessReport(
        schema_version=DATA_FRESHNESS_SCHEMA_VERSION,
        evaluated_at=_as_utc(now),
        snapshot_run_id=snapshot_run_id,
        snapshot_created_at=_as_utc(snapshot_created_at) if snapshot_created_at else None,
        status=report_status,
        summary=summary,
        sources=source_list,
    )


__all__ = [
    "CLOCK_SKEW_TOLERANCE_SECONDS",
    "DATA_FRESHNESS_SCHEMA_VERSION",
    "DataFreshnessReport",
    "DataFreshnessSummary",
    "ExchangeSessionWindow",
    "FreshnessAvailability",
    "FreshnessCounts",
    "FreshnessReasonCode",
    "FreshnessScheduleKind",
    "FreshnessStatus",
    "FreshnessTier",
    "MarketClockState",
    "ReportFreshnessStatus",
    "SessionCalendarProvider",
    "SourceFreshness",
    "SourceFreshnessSpec",
    "SourceLineFreshness",
    "SourceLineObservation",
    "StaticSessionCalendarProvider",
    "build_freshness_report",
    "classify_market_clock",
    "evaluate_line_freshness",
    "evaluate_source_freshness",
    "in_local_window",
    "latest_due_local_slot",
    "max_local_slot_gap_seconds",
    "next_local_slot",
    "next_local_window_open",
    "parse_utc_timestamp",
    "publish_period_start_utc",
    "publisher_local_date",
]
