from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from trading_max.application.errors import StageExecutionError
from trading_max.application.stages import StageRegistry, StageResult
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.models import SecuritySearchResult, WatchlistAddRequest
from trading_max_api.routes.research import add_watchlist_item
from trading_max_api.typed_jobs import TypedJobManager
from trading_max_api.watchlist import WatchlistStore


def manager_at(root, run_stage):
    manager = TypedJobManager(ArtifactStore(root), WatchlistStore(root))
    manager.registry = StageRegistry(
        [
            SimpleNamespace(
                name=name,
                version="synthetic",
                run=lambda context, name=name: run_stage(name, context),
            )
            for name in manager.registry.names()
        ]
    )
    return manager


def add_ticker(manager, ticker):
    state = SimpleNamespace(jobs=manager, watchlist=manager.watchlist, analysis=Mock())
    return add_watchlist_item(
        WatchlistAddRequest(
            security=SecuritySearchResult(
                ticker=ticker, name=ticker, exchange="US", bloomberg_ticker=ticker, figi=""
            )
        ),
        SimpleNamespace(app=SimpleNamespace(state=state)),
    )


@pytest.mark.parametrize("failure_stage", ["broker.sync", "snapshot.publish"])
def test_accepted_watchlist_requests_survive_account_failure_and_restart(tmp_path, failure_stage):
    accepted = []
    runs = []

    def run_stage(name, context):
        if context.scope == "accounts" and name == failure_stage:
            with ThreadPoolExecutor(2) as pool:
                accepted.extend(pool.map(lambda ticker: add_ticker(jobs, ticker), ["AAA", "BBB"]))
            raise StageExecutionError("synthetic.failure", "Account refresh failed")
        if name == "market.snapshot":
            runs.append(sorted(context.tickers))
        return StageResult()

    with closing(manager_at(tmp_path, run_stage)) as jobs:
        account = jobs.submit("accounts", skip_sync=False)
        with closing(jobs._build_worker(worker_id="first", lease_seconds=60)) as worker:
            assert worker.run_once()
        assert len(accepted) == 2
        assert all(item.job is None and "follow-up" in item.message for item in accepted)
        assert jobs.get(account.job_id).status == "failed"

    with closing(manager_at(tmp_path, run_stage)) as restarted:
        with closing(restarted._build_worker(worker_id="second", lease_seconds=60)) as worker:
            assert worker.run_once()
            assert not worker.run_once()
        assert runs == [["AAA", "BBB"]]
        assert restarted.get(account.job_id).status == "failed"
        assert restarted.get(account.job_id).tickers == []


def test_retries_keep_original_tickers_and_only_queue_new_requests_once(tmp_path):
    runs = []

    def run_stage(name, context):
        if name == "market.snapshot":
            runs.append(context.tickers)
            if len(runs) <= 3:
                add_ticker(jobs, "BBB")
                raise StageExecutionError("synthetic.retry", "Retry", retryable=True)
        return StageResult()

    with closing(manager_at(tmp_path, run_stage)) as jobs:
        first = add_ticker(jobs, "AAA").job
        with closing(jobs._build_worker(worker_id="retry", lease_seconds=60)) as worker:
            for _ in range(2):
                assert worker.run_once()
                assert len(jobs.list()) == 1
                assert jobs.get(first.job_id).status == "queued"
            assert worker.run_once()
            assert jobs.get(first.job_id).status == "failed"
            assert worker.run_once()
            assert not worker.run_once()
        assert runs == [("AAA",)] * 3 + [("BBB",)]


def test_failed_follow_up_insert_is_retried_after_restart(tmp_path):
    def run_stage(name, context):
        return StageResult()

    with closing(manager_at(tmp_path, run_stage)) as jobs:
        first = add_ticker(jobs, "AAA").job
        add_ticker(jobs, "BBB")
        with jobs.database.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER fail_insert BEFORE INSERT ON job_stages "
                "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
            )
        with closing(jobs._build_worker(worker_id="first", lease_seconds=60)) as worker:
            assert worker.run_once()
        assert jobs.get(first.job_id).status == "succeeded"
        assert len(jobs.list()) == 1

    with ExitStack() as stack:
        managers = [stack.enter_context(closing(manager_at(tmp_path, run_stage))) for _ in range(2)]
        workers = [
            stack.enter_context(
                closing(manager._build_worker(worker_id=f"recover-{i}", lease_seconds=60))
            )
            for i, manager in enumerate(managers)
        ]
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(lambda worker: worker.run_once(), workers)) == [False, True]
        assert not workers[0].run_once()
        assert managers[0].list()[0].tickers == ["BBB"]


def test_new_requests_during_follow_up_survive_cancellation_and_success(tmp_path):
    runs = []

    def run_stage(name, context):
        if name == "market.snapshot":
            runs.append(context.tickers)
            if context.tickers == ("BBB",):
                add_ticker(jobs, "CCC")
        return StageResult()

    with closing(manager_at(tmp_path, run_stage)) as jobs:
        first = add_ticker(jobs, "AAA").job
        add_ticker(jobs, "BBB")
        jobs.cancel(first.job_id)
        with closing(jobs._build_worker(worker_id="worker", lease_seconds=60)) as worker:
            assert worker.run_once()
            assert worker.run_once()
            assert not worker.run_once()
        assert runs == [("BBB",), ("CCC",)]
