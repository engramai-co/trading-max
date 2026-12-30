from __future__ import annotations

from pathlib import Path

import pytest
from trading_max.application import StageRegistry
from trading_max.infrastructure import (
    ContentAddressedArtifactStore,
    SnapshotStore,
)
from trading_max.synthesis.providers import FakeProvider
from trading_max.worker import DurableWorker
from trading_max_api.analysis_context import _compact_decision_review
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.models import SecuritySearchResult
from trading_max_api.provider_runtime import ProviderRuntimeError
from trading_max_api.typed_analysis import TypedAnalysisManager
from trading_max_api.watchlist import WatchlistStore


class _FixtureContext:
    def build(self, manifest, lens, ticker):
        return {
            "snapshotRunId": manifest.run_id,
            "lens": lens,
            "ticker": ticker,
            "dashboard": {
                "totalValueGbp": 100,
                "holdings": [],
                "lookthrough": {},
            },
        }


def _manager(state: Path) -> TypedAnalysisManager:
    return TypedAnalysisManager(
        ArtifactStore(state),
        WatchlistStore(state),
        provider="fake",
        model="trading_max-fake-v1",
        context_builder=_FixtureContext(),  # type: ignore[arg-type]
        synthesis_provider=FakeProvider(),
    )


def test_typed_analysis_prefers_persisted_provider_factory_at_startup(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    provider = FakeProvider()
    manager = TypedAnalysisManager(
        ArtifactStore(state),
        WatchlistStore(state),
        provider="deepseek",
        model="deepseek-v4-flash",
        provider_factory=lambda: provider,
    )
    try:
        assert manager.provider is provider
    finally:
        manager.close()


def _seed_snapshot(state: Path) -> None:
    artifacts = ContentAddressedArtifactStore(state / "artifacts")
    source = artifacts.put_json(
        key="research/fixture.json",
        payload={"as_of": "2026-08-07", "rows": []},
        kind="fixture",
        producer_version="test-v1",
    )
    SnapshotStore(state).publish(
        scope="research",
        source="typed-analysis-test",
        artifacts=[source],
    )


def test_disabled_analysis_rejects_new_and_previously_queued_runs(tmp_path, monkeypatch):
    state = tmp_path / "state"
    _seed_snapshot(state)
    manager = _manager(state)
    queued = manager.submit(lenses=["watchlist_opportunity_map"])
    manager.enabled = False
    monkeypatch.setattr(
        manager.synthesis, "analyze", lambda *args, **kwargs: pytest.fail("unexpected LLM call")
    )
    monkeypatch.setattr(
        manager.taxonomy_workflow,
        "execute",
        lambda *args, **kwargs: pytest.fail("unexpected taxonomy call"),
    )
    try:
        with pytest.raises(ProviderRuntimeError, match="analysis_disabled"):
            manager.submit(lenses=["daily_cio_brief"])
        assert manager.provider_available() is False
        manager.execute(queued.run_id, force=True)
        result = manager.get(queued.run_id)
        assert result.status.value == "failed"
        assert any("analysis_disabled" in error for error in result.errors)
        assert result.artifact_ids == []
    finally:
        manager.close()


def test_typed_analysis_runs_in_worker_and_reuses_identical_artifact(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    _seed_snapshot(state)
    manager = _manager(state)
    worker = DurableWorker(
        manager.queue,
        StageRegistry([manager.stage()]),
        worker_id="analysis-test-worker",
    )
    try:
        first = manager.submit(lenses=["daily_cio_brief"], force=True)
        assert worker.run_once() is True
        completed = manager.get(first.run_id)
        assert completed.status.value == "succeeded"
        assert len(completed.artifact_ids) == 1
        first_artifact = manager.get_artifact(completed.artifact_ids[0])
        assert first_artifact.fake is True
        assert first_artifact.analysis_id == "daily_cio_brief"
        assert first_artifact.input_hash
        persisted = manager.artifacts.get_json(completed.artifact_ids[0]).payload
        assert persisted["analysis_id"] == "daily_cio_brief"
        assert "page" not in persisted

        second = manager.submit(lenses=["daily_cio_brief"])
        assert worker.run_once() is True
        cached = manager.get(second.run_id)
        assert cached.status.value == "succeeded"
        assert cached.cached is True
        assert cached.artifact_ids == completed.artifact_ids
    finally:
        worker.close()
        manager.close()


def test_latest_analysis_rechecks_pinned_snapshot_after_pruning(tmp_path):
    _seed_snapshot(tmp_path)
    manager = _manager(tmp_path)
    try:
        run = manager.submit(lenses=["daily_cio_brief"])
        manager.execute(run.run_id, force=True)
        pin = run.snapshot_run_id
        _seed_snapshot(tmp_path)
        assert manager.latest(lens="daily_cio_brief", snapshot_run_id=pin).snapshot_run_id == pin
        assert pin in ArtifactStore(tmp_path).prune_snapshots(keep_recent=1, keep_monthly=0)
        with pytest.raises(FileNotFoundError, match="snapshot not found"):
            manager.latest(lens="daily_cio_brief", snapshot_run_id=pin)
    finally:
        manager.close()


def test_typed_analysis_run_state_survives_manager_restart(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _seed_snapshot(state)
    first = _manager(state)
    queued = first.submit(lenses=["daily_cio_brief"], force=True)
    first.close()

    second = _manager(state)
    worker = DurableWorker(
        second.queue,
        StageRegistry([second.stage()]),
        worker_id="analysis-restart-worker",
    )
    try:
        assert worker.run_once() is True
        assert second.get(queued.run_id).status.value == "succeeded"
    finally:
        worker.close()
        second.close()


def test_taxonomy_audit_is_not_exposed_as_analysis_artifact(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _seed_snapshot(state)
    manager = _manager(state)
    item = manager.watchlist.add(
        SecuritySearchResult(
            ticker="BE",
            name="Bloom Energy Corp",
            exchange="NYSE",
            bloomberg_ticker="BE US Equity",
            figi="",
        )
    )
    manager.taxonomy_workflow.record_pending(item, provider_available=True)
    worker = DurableWorker(
        manager.queue,
        StageRegistry([manager.stage()]),
        worker_id="taxonomy-artifact-boundary-worker",
    )
    try:
        submitted = manager.submit(lenses=["watchlist_opportunity_map"], force=True)
        assert worker.run_once() is True
        completed = manager.get(submitted.run_id)
        assert completed.status.value == "succeeded"
        assert len(completed.artifact_ids) == 1
        assert manager.get_artifact(completed.artifact_ids[0]).analysis_id == (
            "watchlist_opportunity_map"
        )
        assert manager.watchlist.items()[0].taxonomy_status == "unclassified"
        taxonomy_audits = list((state / "taxonomy-workflows" / "BE").glob("*.json"))
        assert len(taxonomy_audits) == 2
    finally:
        worker.close()
        manager.close()


def test_taxonomy_finishes_even_when_opportunity_synthesis_fails(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _seed_snapshot(state)
    manager = _manager(state)
    item = manager.watchlist.add(
        SecuritySearchResult(
            ticker="GOOGL",
            name="Alphabet Inc Class A",
            exchange="NASDAQ",
            bloomberg_ticker="GOOGL US Equity",
            figi="",
        )
    )
    manager.taxonomy_workflow.record_pending(item, provider_available=True)

    def fail_synthesis(*_args, **_kwargs):
        raise RuntimeError("synthetic opportunity-map failure")

    manager.synthesis.analyze = fail_synthesis  # type: ignore[method-assign]
    try:
        submitted = manager.submit(lenses=["watchlist_opportunity_map"], force=True)
        manager.execute(submitted.run_id, force=True)
        completed = manager.get(submitted.run_id)
        assert completed.status.value == "failed"
        assert completed.artifact_ids == []
        assert manager.watchlist.items()[0].taxonomy_status == "unclassified"
        assert manager.watchlist.items()[0].taxonomy_decision_id
    finally:
        manager.close()


def test_taxonomy_route_loss_records_unclassified_instead_of_staying_classifying(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    _seed_snapshot(state)

    def provider_factory(workload: str | None = None):
        if workload == "taxonomy":
            raise ProviderRuntimeError("provider_unavailable", "taxonomy route unavailable")
        return FakeProvider()

    manager = TypedAnalysisManager(
        ArtifactStore(state),
        WatchlistStore(state),
        provider="fake",
        model="trading_max-fake-v1",
        context_builder=_FixtureContext(),  # type: ignore[arg-type]
        provider_factory=provider_factory,
    )
    item = manager.watchlist.add(
        SecuritySearchResult(
            ticker="BE",
            name="Bloom Energy Corp",
            exchange="NYSE",
            bloomberg_ticker="BE US Equity",
            figi="",
        )
    )
    manager.taxonomy_workflow.record_pending(item, provider_available=True)
    try:
        submitted = manager.submit(lenses=["watchlist_opportunity_map"], force=True)
        manager.execute(submitted.run_id, force=True)
        completed = manager.get(submitted.run_id)
        assert completed.status.value == "failed"
        classified = manager.watchlist.items()[0]
        assert classified.taxonomy_status == "unclassified"
        assert classified.taxonomy_version is None
        assert classified.taxonomy_decision_id
    finally:
        manager.close()


def test_decision_review_runs_on_demand_and_stays_readable_after_new_snapshots(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    _seed_snapshot(state)
    manager = _manager(state)
    manager.enabled = False
    worker = DurableWorker(
        manager.queue,
        StageRegistry([manager.stage()]),
        worker_id="decision-review-worker",
    )
    try:
        with pytest.raises(ProviderRuntimeError, match="analysis_disabled"):
            manager.submit(lenses=["daily_cio_brief"])
        run = manager.submit(lenses=["decision_review"], ticker="A", force=True)
        assert worker.run_once() is True
        assert manager.get(run.run_id).status.value == "succeeded"
        _seed_snapshot(state)
        artifact = manager.latest(lens="decision_review", ticker="A")
        assert artifact.analysis_id == "decision_review"
        assert artifact.snapshot_run_id == run.snapshot_run_id
        with pytest.raises(FileNotFoundError):
            manager.latest(lens="decision_review", ticker="B")
    finally:
        worker.close()
        manager.close()


def test_decision_review_context_keeps_the_listed_decisions_and_summaries() -> None:
    review = {
        "status": "available",
        "as_of": "2026-11-03",
        "horizon_days": 20,
        "buys": {"count": 2},
        "sells": {"count": 1},
        "round_trip_summary": {"count": 2},
        "decisions": [
            {"date": "2026-10-01", "ticker": "AAA", "side": "buy", "amount_gbp": 10.0},
            {
                "date": "2026-10-12",
                "ticker": "LITE",
                "side": "sell",
                "amount_gbp": 500.0,
                "effect_horizon_gbp": -50.0,
                "quantity": 2.0,
                "events": [{"date": "2026-10-21", "kind": "earnings", "surprise_pct": 8.2}],
            },
        ],
        "round_trips": [{"result_gbp": -1.0}, {"result_gbp": 9.0}],
        "closed_trades": [],
    }
    compact = _compact_decision_review(review)
    assert [row["ticker"] for row in compact["notableDecisions"]] == ["LITE"]
    assert "quantity" not in compact["notableDecisions"][0]
    assert compact["notableDecisions"][0]["events"][0]["kind"] == "earnings"
    assert [row["result_gbp"] for row in compact["largestRoundTrips"]] == [9.0, -1.0]
    assert "a sale whose security then fell" in compact["effectSign"]
    assert _compact_decision_review({"status": "unavailable"}) == {"status": "unavailable"}


def test_embedded_shutdown_leaves_shared_connections_open_during_a_blocked_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    import threading
    import time
    from contextlib import closing

    from starlette.testclient import TestClient
    from trading_max.application import StageResult
    from trading_max_api.app import create_app
    from trading_max_api.config import Settings
    from trading_max_api.typed_analysis import TypedSynthesisStage

    stage_entered = threading.Event()
    start_write = threading.Event()
    write_waiting = threading.Event()

    def write_from_lane(stage, _context):
        stage_entered.set()
        assert start_write.wait(timeout=5)
        with stage.manager.database.transaction(immediate=True):
            pass
        return StageResult()

    monkeypatch.setattr(TypedSynthesisStage, "run", write_from_lane)
    app = create_app(Settings(data_root=tmp_path, embedded_worker=True, worker_poll_seconds=0.05))
    jobs = app.state.jobs
    analysis = app.state.analysis
    preferences = app.state.settings_repository
    close_analysis, close_preferences = analysis.close, preferences.close

    def shorten_shutdown_deadline() -> float:
        request_stop()
        return time.monotonic() + 0.1

    def refuse_shared_close():
        pytest.fail("API closed a shared dependency while the analysis lane was blocked")

    request_stop = jobs.request_stop
    monkeypatch.setattr(jobs, "request_stop", shorten_shutdown_deadline)
    monkeypatch.setattr(analysis, "close", refuse_shared_close)
    monkeypatch.setattr(preferences, "close", refuse_shared_close)
    analysis.database.connection.set_trace_callback(
        lambda statement: write_waiting.set() if statement == "BEGIN IMMEDIATE" else None
    )

    with closing(sqlite3.connect(tmp_path / "trading_max.db", isolation_level=None)) as blocker:
        try:
            with TestClient(app):
                jobs.queue.enqueue(
                    "research",
                    trigger="system",
                    stages=[(TypedSynthesisStage.name, TypedSynthesisStage.version)],
                )
                assert stage_entered.wait(timeout=5)
                blocker.execute("BEGIN IMMEDIATE")
                start_write.set()
                assert write_waiting.wait(timeout=5)
            assert blocker.in_transaction
        finally:
            start_write.set()
            blocker.rollback()
            assert jobs.close(deadline=time.monotonic() + 5)
            close_analysis()
            close_preferences()


def test_seven_lens_typed_analysis_shares_single_minute_turn_and_keeps_concurrency_check(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    import httpx2
    from trading_max.llm import REMOTE_BASE_URLS, spend
    from trading_max.llm import model as llm_model
    from trading_max.llm.spend import RATE_WINDOW_SECONDS, acquire_turn, release_turn
    from trading_max.synthesis.providers.model import ModelProvider
    from trading_max_api.analysis_context import TICKER_LENSES

    state = tmp_path / "state"
    _seed_snapshot(state)
    now = [datetime(2026, 12, 17, 12, 0, tzinfo=UTC)]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)

    from trading_max.synthesis import AnalysisDefinition

    payload_text = (
        FakeProvider()
        .analyze(
            AnalysisDefinition(
                analysis_id="technical_regime", title="Synthetic", prompt_version="v1"
            ),
            {"ticker": "AAPL"},
        )
        .response.model_dump_json(by_alias=True)
    )
    events = [
        {
            "type": "response.created",
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "in_progress",
                "model": "gpt-6-luna",
                "output": [],
                "incomplete_details": None,
            },
            "sequence_number": 0,
        },
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
            },
            "sequence_number": 1,
        },
        {
            "type": "response.content_part.added",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
            "sequence_number": 2,
        },
        {
            "type": "response.output_text.delta",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "delta": payload_text,
            "sequence_number": 3,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": payload_text, "annotations": []}],
            },
            "sequence_number": 4,
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": "gpt-6-luna",
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": payload_text, "annotations": []}
                        ],
                    }
                ],
                "incomplete_details": None,
                "usage": {
                    "input_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 10,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 20,
                },
            },
            "sequence_number": 5,
        },
    ]
    sse_body = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return httpx2.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))
    provider = ModelProvider(
        api_key="synthetic-secret",
        model="gpt-6-luna",
        provider_name="openai",
        base_url=REMOTE_BASE_URLS["openai"],
        max_attempts=1,
    )
    manager = TypedAnalysisManager(
        ArtifactStore(state),
        WatchlistStore(state),
        provider="openai",
        model="gpt-6-luna",
        context_builder=_FixtureContext(),  # type: ignore[arg-type]
        synthesis_provider=provider,
    )
    try:
        for _ in range(5):
            release_turn(manager.database, acquire_turn(manager.database, "openai"))
        run = manager.submit(lenses=list(TICKER_LENSES), ticker="AAPL", force=True)
        manager.execute(run.run_id, force=True)
        done = manager.get(run.run_id)
        assert done.status.value == "succeeded"
        assert len(done.artifact_ids) == 7
        assert calls == 7
        with manager.database.read() as db:
            recent = db.execute(
                "SELECT count(*) FROM model_turns WHERE started_at > ?",
                (now[0].timestamp() - RATE_WINDOW_SECONDS,),
            ).fetchone()[0]
            assert recent == 6

        now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
        held = [acquire_turn(manager.database, "openai") for _ in range(2)]
        blocked = manager.submit(lenses=[TICKER_LENSES[0]], ticker="AAPL", force=True)
        manager.execute(blocked.run_id, force=True)
        assert manager.get(blocked.run_id).status.value == "failed"
        assert calls == 7
        for tid in held:
            release_turn(manager.database, tid)
    finally:
        manager.close()
