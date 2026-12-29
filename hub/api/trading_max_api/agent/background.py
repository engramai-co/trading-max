"""Observe successful publications from both embedded and external workers."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from trading_max.infrastructure import SqliteDatabase
from trading_max.infrastructure.durable_files import exclusive_lock

from ..models import JobRecord
from .overview_roles import full_publication
from .readings import ReadingService
from .roles import BriefTarget, PageRole, RoleTools, role_registry

LOGGER = logging.getLogger("trading_max.assistant.briefs")
LONDON = ZoneInfo("Europe/London")
_MAX_FAILURES = 3
_LIMITS = frozenset(
    {
        "model_rate_limit",
        "model_concurrency_limit",
        "provider_circuit_open",
        "provider_rate_limited",
        "model_daily_limit",
        "model_monthly_limit",
    }
)


def completed_publications(database: SqliteDatabase) -> list[JobRecord]:
    """Read just the completed publication metadata, without expanding job stages or logs."""
    since = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="microseconds")
    with database.read() as db:
        rows = db.execute(
            """SELECT job_id, scope, trigger, skip_sync, scheduled_for, status, created_at,
                      finished_at, snapshot_run_id, tickers_json FROM jobs
               WHERE status='succeeded' AND snapshot_run_id IS NOT NULL AND finished_at>=?
               AND trigger IN ('nightly','research','reconciliation','on_demand')
               ORDER BY finished_at DESC LIMIT 240""",
            (since,),
        ).fetchall()
    return [
        JobRecord.model_validate({**dict(row), "tickers": json.loads(row["tickers_json"])})
        for row in rows
    ]


@dataclass
class BriefWriter:
    readings: ReadingService
    permitted: Callable[[], bool]
    recent_jobs: Callable[[], list[JobRecord]]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    _failures: Counter[tuple[str, str, str]] = field(default_factory=Counter, init=False)
    _failure_day: str | None = field(default=None, init=False)

    async def tick(self) -> None:
        if not self.permitted():
            return
        now = self.clock()
        day = now.astimezone(LONDON).date().isoformat()
        if self._failure_day != day:
            self._failures.clear()
            self._failure_day = day
        if self.readings.full(day):
            return
        recent = await asyncio.to_thread(self.recent_jobs)
        if not recent:
            return
        roles = role_registry().values()
        for job in reversed(recent):
            if not job.finished_at or not now - timedelta(hours=1) <= job.finished_at <= now:
                continue
            if job.status != "succeeded" or job.trigger in {"intraday", "live", "performance"}:
                continue
            for role in roles:
                if role.weekly_fold:
                    continue
                if role.publication_targets and job.snapshot_run_id:
                    deps = self.readings.assistant.deps_for_run(role.page, LONDON.key)
                    try:
                        manifest = await asyncio.to_thread(
                            deps.store.load_manifest, job.snapshot_run_id
                        )
                    except FileNotFoundError:
                        continue
                    reader = RoleTools.pinned(replace(deps, manifest=manifest), role.allowed_tools)
                    targets = await asyncio.to_thread(role.publication_targets, job, reader)
                else:
                    targets = role.scheduled(job) if role.scheduled else []
                for target in targets:
                    if await self.write(job, role, target):
                        return
        local = now.astimezone(LONDON)
        if local.weekday() != 5 or local.hour < 2:
            return
        fold = local.replace(hour=2, minute=0, second=0, microsecond=0)
        cutoff = next(
            (
                j
                for j in recent
                if j.finished_at
                and j.snapshot_run_id
                and full_publication(j)
                and fold - timedelta(days=1) <= j.finished_at <= fold
            ),
            None,
        )
        if cutoff:
            for role in roles:
                if role.weekly_fold and await self.write(
                    cutoff,
                    role,
                    BriefTarget(role.context_schema(), fold.date().isoformat()),
                ):
                    return

    async def write(self, job: JobRecord, role: PageRole, target: BriefTarget) -> bool:
        if not job.snapshot_run_id:
            return False
        if not self.permitted():
            return False
        path = self.readings.database.path
        with ExitStack() as stack:
            try:
                stack.enter_context(exclusive_lock(path.with_name(path.name + ".briefs.lock")))
            except RuntimeError:
                return True
            return await self._write(job, role, target)

    async def _write(self, job: JobRecord, role: PageRole, target: BriefTarget) -> bool:
        key = role.id, role.object_key(target.context), target.slot
        if self._failures[key] >= _MAX_FAILURES or self.readings.attempted(
            role, target.context, target.slot
        ):
            return False
        deps = self.readings.assistant.deps_for_run(role.page, LONDON.key)
        try:
            manifest = await asyncio.to_thread(deps.store.load_manifest, job.snapshot_run_id)
        except FileNotFoundError:
            return False
        stop = False
        async for event in self.readings.events(
            role,
            target.context,
            replace(deps, manifest=manifest),
            scheduled=True,
            permitted=self.permitted,
            slot=target.slot,
            reserve=lambda: self.readings.reserve(
                self.clock().astimezone(LONDON).date().isoformat(),
                role,
                target.context,
                target.slot,
            ),
        ):
            if event.code in _LIMITS:
                stop = True
            elif event.type == "error":
                self._failures[key] += 1
                if self._failures[key] == _MAX_FAILURES:
                    LOGGER.info(
                        "Background brief retry limit reached",
                        extra={"role_id": role.id, "error_code": event.code},
                    )

        return stop or self.readings.full(self.clock().astimezone(LONDON).date().isoformat())

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:
                LOGGER.warning(
                    "Could not check background briefs", extra={"error_type": type(exc).__name__}
                )
            await asyncio.sleep(30)
