"""Idempotent ten-minute scheduler for lightweight account-value anchors."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from .job_errors import JobConflict
from .models import (
    IntradaySchedule,
    JobRecord,
    JobStatus,
    PerformanceSchedule,
    SnapshotFlowVerification,
)

LOGGER = logging.getLogger(__name__)


class IntradaySchedulerJobs(Protocol):
    def list(self, limit: int = 20) -> list[JobRecord]: ...

    def submit(
        self,
        scope: str,
        *,
        skip_sync: bool,
        trigger: str,
        scheduled_for: datetime,
    ) -> JobRecord: ...


def _clock(value: str) -> time:
    try:
        hour_text, minute_text = value.split(":", 1)
        parsed = time(hour=int(hour_text), minute=int(minute_text))
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"invalid intraday time: {value!r}") from exc
    return parsed


class IntradayScheduler:
    """Submit at most one current-slot job and never replay missed slots."""

    def __init__(
        self,
        jobs: IntradaySchedulerJobs,
        *,
        enabled: bool,
        timezone: str,
        interval_seconds: int,
        window_start: str,
        window_end: str,
        weekdays: tuple[int, ...],
        scope: str = "intraday",
        trigger: str = "intraday",
        legacy_triggers: tuple[str, ...] = (),
        performance: bool = False,
        should_submit: Callable[[], bool] | None = None,
        flow_diagnostics: Callable[[], SnapshotFlowVerification] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if interval_seconds < 60:
            raise ValueError("interval_seconds must be at least 60")
        self.jobs = jobs
        self.enabled = enabled
        self.timezone_name = timezone
        self.zone = ZoneInfo(timezone)
        self.interval_seconds = interval_seconds
        self.window_start = _clock(window_start)
        self.window_end = _clock(window_end)
        if self.window_start > self.window_end or (
            self.window_start == self.window_end != time(0, 0)
        ):
            raise ValueError(
                "intraday window start must be before its end; 00:00 to 00:00 means 24 hours"
            )
        self.full_day = self.window_start == self.window_end
        self.weekdays = tuple(sorted(set(weekdays)))
        if not self.weekdays or any(day not in range(1, 8) for day in self.weekdays):
            raise ValueError("weekdays must contain ISO weekdays from 1 to 7")
        self.scope = scope
        self.trigger = trigger
        self.triggers = (trigger, *legacy_triggers)
        self.performance = performance
        self.should_submit = should_submit
        self.flow_diagnostics = flow_diagnostics
        self._material_change_triggered = False
        self._now = now or (lambda: datetime.now(UTC))
        self.enabled_at: datetime | None = self._now().astimezone(UTC) if self.enabled else None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_observed_job_state: tuple[str, JobStatus] | None = None
        self._last_error: str | None = None
        self._consecutive_failures = 0
        self._submitted_count = 0
        self._skipped_busy_count = 0
        self._retry_at: datetime | None = None

    @property
    def window_label(self) -> tuple[str, str]:
        return (
            self.window_start.strftime("%H:%M"),
            self.window_end.strftime("%H:%M"),
        )

    def _in_window(self, local: datetime) -> bool:
        return local.isoweekday() in self.weekdays and (
            self.full_day or self.window_start <= local.time() < self.window_end
        )

    def _window_start(self, day: date) -> datetime:
        return datetime.combine(day, self.window_start, tzinfo=self.zone)

    def _next_window(self, local: datetime) -> datetime:
        for offset in range(8):
            candidate_date = local.date() + timedelta(days=offset)
            if candidate_date.isoweekday() in self.weekdays:
                start = self._window_start(candidate_date)
                if offset > 0 or local < start:
                    return start
        return self._window_start(local.date() + timedelta(days=8))

    def _floor_slot(self, local: datetime) -> datetime:
        start = self._window_start(local.date())
        elapsed = max(0, int((local - start).total_seconds()))
        bucket = elapsed - elapsed % self.interval_seconds
        return start + timedelta(seconds=bucket)

    def _next_boundary(self, local: datetime) -> datetime:
        return self._floor_slot(local) + timedelta(seconds=self.interval_seconds)

    def slot_for(self, instant: datetime) -> datetime:
        """Return the UTC start of the interval slot covering ``instant``."""

        return self._floor_slot(instant.astimezone(self.zone)).astimezone(UTC)

    def first_due_at(self, enrolled_at: datetime) -> datetime:
        """Return when a newly enabled/enrolled source first becomes overdue.

        Outside the schedule window the scheduler submits as soon as the window
        opens (not one full interval later); inside the window it submits the
        current slot immediately and the slot closes at ``_next_boundary``.
        """

        local = enrolled_at.astimezone(self.zone)
        if not self._in_window(local):
            return self._next_window(local).astimezone(UTC)
        return self._next_boundary(local).astimezone(UTC)

    def latest_attempt(self) -> JobRecord | None:
        """Return the newest job for this scheduler's triggers without mutating state."""

        latest, _counts = self._intraday_summary()
        return latest

    def _intraday_jobs(self) -> list[JobRecord]:
        return [record for record in self.jobs.list(limit=5_000) if record.trigger in self.triggers]

    def _intraday_summary(self) -> tuple[JobRecord | None, dict[str, int]]:
        summary = getattr(self.jobs, "trigger_summary", None)
        if callable(summary):
            latest_jobs: list[JobRecord] = []
            counts: dict[str, int] = {}
            for trigger in self.triggers:
                latest, trigger_counts = summary(trigger)
                if latest is not None:
                    latest_jobs.append(latest)
                for status, count in trigger_counts.items():
                    counts[status] = counts.get(status, 0) + count
            return (
                max(latest_jobs, key=lambda record: record.created_at) if latest_jobs else None,
                counts,
            )
        jobs = self._intraday_jobs()
        counts = {
            status.value: sum(record.status == status for record in jobs) for status in JobStatus
        }
        return (next(iter(jobs), None), counts)

    def _attempt_for(self, slot: datetime) -> JobRecord | None:
        slot_utc = slot.astimezone(UTC)
        latest, _counts = self._intraday_summary()
        if (
            latest is not None
            and latest.scheduled_for is not None
            and latest.scheduled_for.astimezone(UTC) == slot_utc
        ):
            return latest
        return None

    def _observe_latest(self, latest: JobRecord | None = None) -> JobRecord | None:
        if latest is None:
            latest, _counts = self._intraday_summary()
        if latest is None:
            return latest
        state = (latest.job_id, latest.status)
        if state == self._last_observed_job_state:
            return latest
        self._last_observed_job_state = state
        if latest.status in {JobStatus.FAILED, JobStatus.INTERRUPTED}:
            self._consecutive_failures += 1
            self._last_error = latest.error
            LOGGER.warning(
                "intraday slot failed",
                extra={
                    "job_id": latest.job_id,
                    "scheduled_for": latest.scheduled_for,
                    "consecutive_failures": self._consecutive_failures,
                },
            )
            if self._consecutive_failures >= 3:
                LOGGER.error(
                    "intraday refresh has reached the failure alert threshold",
                    extra={"consecutive_failures": self._consecutive_failures},
                )
        elif latest.status == JobStatus.SUCCEEDED:
            self._consecutive_failures = 0
            self._last_error = None
        return latest

    def status(self) -> IntradaySchedule:
        start_label, end_label = self.window_label
        latest, counts = self._intraday_summary()
        last_job = self._observe_latest(latest)
        succeeded_count = counts.get(JobStatus.SUCCEEDED.value, 0)
        failed_count = counts.get(JobStatus.FAILED.value, 0) + counts.get(
            JobStatus.INTERRUPTED.value,
            0,
        )
        flow_status = (
            self.flow_diagnostics() if self.flow_diagnostics else SnapshotFlowVerification()
        )
        submitted_count = sum(counts.values())
        if not self.enabled:
            model = PerformanceSchedule if self.performance else IntradaySchedule
            return model(
                enabled=False,
                timezone=self.timezone_name,
                interval_seconds=self.interval_seconds,
                window_start=start_label,
                window_end=end_label,
                weekdays=list(self.weekdays),
                last_job=last_job,
                consecutive_failures=self._consecutive_failures,
                submitted_count=submitted_count,
                succeeded_count=succeeded_count,
                failed_count=failed_count,
                **flow_status.model_dump(),
                skipped_busy_count=self._skipped_busy_count,
                last_error=self._last_error,
                **(
                    {"material_change_triggered": self._material_change_triggered}
                    if self.performance
                    else {}
                ),
            )
        now = self._now().astimezone(self.zone)
        if not self._in_window(now):
            next_run = self._next_window(now)
        else:
            slot = self._floor_slot(now)
            next_run = (
                self._next_boundary(now)
                if self._attempt_for(slot) is not None
                else max(now, self._retry_at)
                if self._retry_at is not None
                else now
            )
        model = PerformanceSchedule if self.performance else IntradaySchedule
        return model(
            enabled=True,
            timezone=self.timezone_name,
            interval_seconds=self.interval_seconds,
            window_start=start_label,
            window_end=end_label,
            weekdays=list(self.weekdays),
            next_run_at=next_run.astimezone(UTC),
            last_job=last_job,
            consecutive_failures=self._consecutive_failures,
            submitted_count=submitted_count,
            succeeded_count=succeeded_count,
            failed_count=failed_count,
            **flow_status.model_dump(),
            skipped_busy_count=self._skipped_busy_count,
            last_error=self._last_error,
            **(
                {"material_change_triggered": self._material_change_triggered}
                if self.performance
                else {}
            ),
        )

    def _tick(self) -> float:
        if not self.enabled:
            return 3600.0
        now = self._now().astimezone(self.zone)
        if not self._in_window(now):
            next_run = self._next_window(now)
            return max(1.0, min((next_run - now).total_seconds(), 3600.0))

        slot = self._floor_slot(now)
        self._retry_at = None
        if self._attempt_for(slot) is None:
            if self.should_submit is not None and not self.should_submit():
                self._material_change_triggered = False
                return max(
                    1.0,
                    min((self._next_boundary(now) - now).total_seconds(), 3600.0),
                )
            self._material_change_triggered = False
            try:
                # Admission owns priority. In particular, a scheduled performance
                # job must not suppress the live observation for the same slot.
                self.jobs.submit(
                    self.scope,
                    skip_sync=self.scope == "performance",
                    trigger=self.trigger,
                    scheduled_for=slot.astimezone(UTC),
                )
            except JobConflict:
                self._skipped_busy_count += 1
                delay = max(1.0, min(30.0, (self._next_boundary(now) - now).total_seconds()))
                self._retry_at = now + timedelta(seconds=delay)
                LOGGER.info(
                    "intraday slot deferred while another job has priority",
                    extra={"slot": slot.astimezone(UTC)},
                )
                # Retry the current slot, never a backlog of older observations.
                return delay
            else:
                self._submitted_count += 1
                LOGGER.info(
                    "intraday slot submitted",
                    extra={"slot": slot.astimezone(UTC)},
                )
        next_boundary = self._next_boundary(now)
        return max(1.0, min((next_boundary - now).total_seconds(), 3600.0))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                delay = self._tick()
            except Exception:
                LOGGER.exception("intraday scheduler tick failed")
                delay = 60.0
            self._wake.wait(delay)
            self._wake.clear()

    def configure(self, *, enabled: bool) -> None:
        was_enabled = self.enabled
        self.enabled = bool(enabled)
        if self.enabled and not was_enabled:
            self.enabled_at = self._now().astimezone(UTC)
        elif not self.enabled:
            self.enabled_at = None
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="trading_max-intraday",
            daemon=True,
        )
        self._thread.start()

    def close(self, *, timeout: float = 5) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)


__all__ = ["IntradayScheduler"]
