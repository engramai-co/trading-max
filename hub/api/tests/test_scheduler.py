from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import DEFAULT_FULL_REFRESH_TIMES
from trading_max_api.scheduler import NightlyScheduler
from trading_max_api.typed_jobs import TypedJobManager
from trading_max_api.watchlist import SecuritySearchService, WatchlistStore


@pytest.fixture
def research_jobs(tmp_path):
    jobs = TypedJobManager(ArtifactStore(tmp_path), WatchlistStore(tmp_path))
    yield jobs
    jobs.close()


def _schedule(jobs, now, *, reconciliation="22:30"):
    return NightlyScheduler(
        jobs,
        enabled=True,
        timezone="Europe/London",
        local_times=DEFAULT_FULL_REFRESH_TIMES,
        reconciliation_local_time=reconciliation,
        now=lambda: now,
    )


def test_both_early_closes_add_research_once_across_restarts(research_jobs):
    for hour, minute in ((12, 0), (13, 30), (17, 30), (19, 0), (22, 30)):
        now = datetime(2026, 12, 24, hour, minute, tzinfo=UTC)
        scheduler = _schedule(research_jobs, now)
        scheduler._tick()
        job = research_jobs.get(research_jobs.active_job_id)
        assert job.scheduled_for == now
        stages = {stage.name for stage in job.stages}
        assert "market.snapshot" in stages
        if hour == 22:
            assert (job.scope, job.trigger, job.skip_sync) == ("all", "reconciliation", False)
            assert "broker.sync" in stages
        else:
            assert (job.scope, job.trigger, job.skip_sync) == ("research", "research", True)
            assert "broker.sync" not in stages
        research_jobs.cancel(job.job_id)
        _schedule(research_jobs, now)._tick()
        assert research_jobs.active_job_id is None


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-12-23T12:00Z", "2026-12-23T17:30Z"),
        ("2026-12-25T12:00Z", "2026-12-25T17:30Z"),
        ("2026-12-31T12:00Z", "2026-12-31T13:30Z"),
        ("2026-11-27T17:30Z", "2026-11-27T19:00Z"),
        ("2025-07-03T16:30Z", "2025-07-03T18:00Z"),
    ],
)
def test_next_research_uses_actual_exchange_sessions(research_jobs, now, expected):
    scheduler = _schedule(research_jobs, datetime.fromisoformat(now))
    scheduler._tick()
    assert scheduler.status().next_run_at == datetime.fromisoformat(expected)
    assert scheduler.local_times == DEFAULT_FULL_REFRESH_TIMES


@pytest.mark.parametrize(
    ("reconciliation", "expected", "trigger"),
    [
        ("13:30", "13:30", "reconciliation"),
        ("13:31", "13:31", "reconciliation"),
        ("22:30", "13:30", "research"),
    ],
)
def test_busy_main_lane_keeps_regular_slots_and_prioritises_reconciliation(
    research_jobs, reconciliation, expected, trigger
):
    now = datetime(2026, 12, 24, 13, 29, tzinfo=UTC)
    scheduler = NightlyScheduler(
        research_jobs,
        enabled=True,
        timezone="Europe/London",
        local_times=("12:00", reconciliation),
        reconciliation_local_time=reconciliation,
        now=lambda: now,
    )
    scheduler._tick()
    noon = research_jobs.get(research_jobs.active_job_id)
    assert noon.scheduled_for == now.replace(hour=12, minute=0)
    now = now.replace(minute=30)
    assert scheduler._tick() == 30
    assert research_jobs.active_job_id == noon.job_id
    research_jobs.cancel(noon.job_id)
    now = now.replace(minute=31)
    scheduler._tick()
    job = research_jobs.get(research_jobs.active_job_id)
    assert job.scheduled_for == datetime.fromisoformat(f"2026-12-24T{expected}Z")
    assert job.trigger == trigger and job.skip_sync == (trigger == "research")
    research_jobs.cancel(job.job_id)
    scheduler._tick()
    assert research_jobs.active_job_id is None


def test_disabled_and_expired_early_closes_do_not_run(research_jobs):
    now = datetime(2026, 12, 24, 13, 30, tzinfo=UTC)
    scheduler = _schedule(research_jobs, now)
    scheduler._tick()
    noon = research_jobs.get(research_jobs.active_job_id)
    assert noon.scheduled_for == now.replace(hour=12, minute=0)
    research_jobs.cancel(noon.job_id)
    scheduler.configure(enabled=False)
    scheduler._tick()
    assert scheduler.status().next_run_at is None
    _schedule(research_jobs, now, reconciliation=None)._tick()
    expired = _schedule(research_jobs, now.replace(hour=16))
    expired._tick()
    assert expired.status().next_run_at == now.replace(hour=17)
    assert research_jobs.active_job_id is None


def test_missed_full_refresh_slot_is_submitted_once(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    jobs = TypedJobManager(store, WatchlistStore(tmp_path / "runtime"))
    fixed_now = datetime(2026, 8, 2, 7, 15, tzinfo=UTC)
    scheduler = NightlyScheduler(
        jobs,
        enabled=True,
        timezone="Europe/London",
        local_times=("06:30", "12:00", "17:30", "22:30"),
        now=lambda: fixed_now,
    )
    try:
        assert scheduler.status().next_run_at == fixed_now
        scheduler._tick()
        nightly = [job for job in jobs.list() if job.trigger == "nightly"]
        assert len(nightly) == 1
        assert nightly[0].scope == "all"
        assert "research.technical" in [stage.name for stage in nightly[0].stages]
        assert nightly[0].scheduled_for is not None
        assert scheduler.status().next_run_at == datetime(2026, 8, 2, 11, 0, tzinfo=UTC)
        assert scheduler.status().local_times == ["06:30", "12:00", "17:30", "22:30"]

        scheduler._tick()
        assert len([job for job in jobs.list() if job.trigger == "nightly"]) == 1
    finally:
        scheduler.close()
        jobs.close()


def test_scheduler_submits_only_the_latest_missed_slot_without_replaying_backlog(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    jobs = TypedJobManager(store, WatchlistStore(tmp_path / "runtime"))
    fixed_now = datetime(2026, 8, 2, 18, 0, tzinfo=UTC)
    scheduler = NightlyScheduler(
        jobs,
        enabled=True,
        timezone="Europe/London",
        local_times=("06:30", "12:00", "17:30", "22:30"),
        now=lambda: fixed_now,
    )
    try:
        scheduler._tick()
        nightly = [job for job in jobs.list() if job.trigger == "nightly"]
        assert len(nightly) == 1
        assert nightly[0].scheduled_for == datetime(2026, 8, 2, 16, 30, tzinfo=UTC)
        assert scheduler.status().next_run_at == datetime(2026, 8, 2, 21, 30, tzinfo=UTC)

        scheduler._tick()
        assert len([job for job in jobs.list() if job.trigger == "nightly"]) == 1
    finally:
        scheduler.close()
        jobs.close()


def test_research_scheduler_coalesces_last_slot_into_daily_reconciliation(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    jobs = TypedJobManager(store, WatchlistStore(tmp_path / "runtime"))
    now = datetime(2026, 8, 2, 22, 0, tzinfo=UTC)
    scheduler = NightlyScheduler(
        jobs,
        enabled=True,
        timezone="Europe/London",
        local_times=("06:30", "12:00", "17:30", "22:30"),
        reconciliation_local_time="22:30",
        now=lambda: now,
    )
    try:
        scheduler._tick()
        scheduled = jobs.list()
        assert len(scheduled) == 1
        assert scheduled[0].scope == "all"
        assert scheduled[0].trigger == "reconciliation"
        assert scheduled[0].skip_sync is False
    finally:
        scheduler.close()
        jobs.close()


def test_status_and_submission_do_not_materialize_completed_job_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    jobs = TypedJobManager(store, WatchlistStore(tmp_path / "runtime"))
    now = datetime(2026, 9, 16, 19, 0, tzinfo=UTC)
    scheduler = NightlyScheduler(
        jobs,
        enabled=True,
        timezone="UTC",
        local_times=("18:30",),
        now=lambda: now,
    )

    def reject_history(*args: object, **kwargs: object) -> None:
        pytest.fail("scheduler queried the unfiltered job history")

    monkeypatch.setattr(jobs.queue, "list", reject_history)
    try:
        assert scheduler.status().next_run_at == now
        scheduler._tick()
        job = scheduler.status().last_job
        assert job is not None
        assert job.scheduled_for == datetime(2026, 9, 16, 18, 30, tzinfo=UTC)
        assert scheduler.status().next_run_at == datetime(2026, 9, 17, 18, 30, tzinfo=UTC)
        scheduler._tick()
        assert jobs.queue.trigger_summary("nightly")[1] == {"queued": 1}
    finally:
        scheduler.close()
        jobs.close()


def test_scheduled_research_covers_held_listings_and_watchlist(
    tmp_path, monkeypatch, seed_watchlist
):
    watchlist = WatchlistStore(tmp_path)
    seed_watchlist(watchlist, "BE", "TSM")
    watchlist.add(SecuritySearchService(watchlist).exact("QQQ"))
    jobs = TypedJobManager(ArtifactStore(tmp_path), watchlist)
    positions = [
        SimpleNamespace(broker_ticker=code, ticker=code)
        for code in ("TSMl_EQ", "TSM_US_EQ", "HELD_US_EQ", "READY.L", "UNKNOWN_MARKET")
    ]
    monkeypatch.setattr(
        jobs,
        "_latest_account_metrics",
        lambda profile: (
            SimpleNamespace(
                positions=positions, model_dump=lambda: {"positions": [vars(p) for p in positions]}
            )
            if profile == "invest"
            else None
        ),
    )
    now = datetime(2026, 11, 11, 17, 31, tzinfo=UTC)
    scheduler = NightlyScheduler(
        jobs,
        enabled=True,
        timezone="Europe/London",
        local_times=("17:30", "22:30"),
        reconciliation_local_time="22:30",
        now=lambda: now,
    )
    try:
        scheduler._tick()
        [job] = jobs.list()
        assert job.trigger == "research"
        assert job.tickers == ["BE", "TSM", "QQQ", "TSM.L", "HELD", "READY.L"]
        assert watchlist.tickers() == ["BE", "TSM", "QQQ"]
    finally:
        scheduler.close()
        jobs.close()
