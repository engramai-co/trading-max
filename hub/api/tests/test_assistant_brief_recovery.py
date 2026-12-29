import asyncio
import multiprocessing
import os
from datetime import UTC, datetime, timedelta

from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from trading_max_api.agent.background import LONDON, BriefWriter
from trading_max_api.agent.overview_roles import OverviewContext
from trading_max_api.agent.roles import role_registry
from trading_max_api.agent.service import BoundModel
from trading_max_api.artifacts import ArtifactStore

from .test_assistant_readings import DAILY, job, sample

AT = datetime(2026, 6, 11, 10, tzinfo=UTC)


def _crash_during_generation(tmp_path):
    service, deps, _, _ = sample(tmp_path)

    async def step(messages, info):
        if messages:
            os._exit(73)
        yield DAILY

    async def bind():
        return BoundModel(FunctionModel(stream_function=step), {})

    service.assistant.bind_background_model = bind
    record = job(AT, deps.snapshot_id)
    asyncio.run(BriefWriter(service, lambda: True, lambda: [record], lambda: AT).tick())


def test_crashed_brief_retries_once_across_concurrent_writers_and_restarts(tmp_path):
    child = multiprocessing.get_context("spawn").Process(
        target=_crash_during_generation, args=(tmp_path,)
    )
    child.start()
    child.join(timeout=60)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 73
    original = ArtifactStore(tmp_path).latest_manifest().run_id
    record = job(AT, original)
    now = AT + timedelta(minutes=1)

    def writer(service):
        return BriefWriter(service, lambda: True, lambda: [record], lambda: now)

    service, _, _, _ = sample(tmp_path)
    other, _, concurrent_calls, _ = sample(tmp_path, daily=True)
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def step(messages, info):
        if len(messages) == 1:
            calls.append(1)
            started.set()
            await finish.wait()
            yield {0: DeltaToolCall("read_observations", "{}")}
        else:
            yield DAILY

    async def bind():
        return BoundModel(FunctionModel(stream_function=step), {})

    service.assistant.bind_background_model = bind
    with service.database.read() as db:
        assert not db.execute("SELECT 1 FROM assistant_readings").fetchone()
        assert not db.execute("SELECT 1 FROM assistant_brief_attempts").fetchone()

    async def retry():
        task = asyncio.create_task(writer(service).tick())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await writer(other).tick()
            assert concurrent_calls == []
        finally:
            finish.set()
            await task

    asyncio.run(retry())
    assert len(calls) == 1
    restarted, newer, later_calls, _ = sample(tmp_path, daily=True)
    asyncio.run(writer(restarted).tick())
    record = job(AT, newer.snapshot_id)
    asyncio.run(writer(restarted).tick())
    assert later_calls == []
    reading = restarted.cached(role_registry()["daily"], OverviewContext(), None)
    assert reading.snapshot_id == original
    with restarted.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM assistant_readings").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM assistant_brief_attempts").fetchone()[0] == 1


def test_failed_brief_completion_rolls_back_reading_and_releases_slot(tmp_path):
    service, deps, calls, _ = sample(tmp_path, daily=True)
    record = job(AT, deps.snapshot_id)
    with service.database.transaction() as db:
        db.execute(
            """CREATE TRIGGER reject_completion BEFORE INSERT ON assistant_brief_attempts
               BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"""
        )
    asyncio.run(BriefWriter(service, lambda: True, lambda: [record], lambda: AT).tick())
    assert calls == ["complex"]
    assert service.cached(role_registry()["daily"], OverviewContext(), None) is None
    assert service.reserve(
        "2026-06-11", role_registry()["daily"], OverviewContext(), AT.astimezone(LONDON).isoformat()
    )
