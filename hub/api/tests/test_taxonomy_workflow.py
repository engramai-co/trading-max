from __future__ import annotations

import json
from pathlib import Path

from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max_api.models import SecuritySearchResult
from trading_max_api.taxonomy_workflow import TaxonomyWorkflowManager
from trading_max_api.watchlist import WatchlistStore


class _UnavailableProvider:
    fake = True
    name = "fake"
    model = "none"


def test_unavailable_provider_persists_audit_without_fabricating_taxonomy(
    tmp_path: Path,
) -> None:
    watchlist = WatchlistStore(tmp_path)
    watchlist.add(
        SecuritySearchResult(
            ticker="GOOGL",
            name="Alphabet Inc Class A",
            exchange="NASDAQ",
            bloomberg_ticker="GOOGL US Equity",
            figi="BBG009S39JX6",
        )
    )
    gics_before = watchlist.items()[0].gics
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    manager = TaxonomyWorkflowManager(tmp_path, watchlist, artifacts)

    artifact_ids = manager.execute(
        {
            "snapshotRunId": "research-20260823",
            "dataAsOf": "2026-08-23",
            "instruments": [{"ticker": "GOOGL", "name": "Alphabet Inc Class A"}],
        },
        _UnavailableProvider(),
    )

    assert len(artifact_ids) == 1
    item = watchlist.items()[0]
    assert item.ticker == "GOOGL"
    assert item.taxonomy_status == "unclassified"
    assert item.taxonomy_version is None
    assert item.taxonomy_decision_id
    assert item.category_id == ""
    assert item.research_theme_id is None
    assert item.gics == gics_before

    audit_path = tmp_path / "taxonomy-workflows" / "GOOGL" / f"{item.taxonomy_decision_id}.json"
    payload = json.loads(audit_path.read_text(encoding="utf-8"))
    assert payload["decisionId"] == item.taxonomy_decision_id
    assert payload["status"] == "unclassified"
    assert payload["outcome"] == "remain_pending"
    assert payload["judgments"] == []
    assert payload["provider"] == "deterministic"
    assert payload["model"] == "none"
    assert len(payload["inputHash"]) == 64

    immutable = artifacts.get_json(artifact_ids[0])
    assert immutable.ref.kind == "taxonomy_decision"
    assert immutable.ref.key == (f"taxonomy-workflows/GOOGL/{item.taxonomy_decision_id}.json")
    assert immutable.payload == payload


def test_available_provider_marks_new_item_classifying_without_blocking_research(
    tmp_path: Path,
) -> None:
    watchlist = WatchlistStore(tmp_path)
    item = watchlist.add(
        SecuritySearchResult(
            ticker="BE",
            name="Bloom Energy Corp",
            exchange="NYSE",
            bloomberg_ticker="BE US Equity",
            figi="BBG001BBH6X2",
        )
    )
    manager = TaxonomyWorkflowManager(
        tmp_path,
        watchlist,
        ContentAddressedArtifactStore(tmp_path / "artifacts"),
    )

    manager.record_pending(item, provider_available=True)

    recorded = watchlist.items()[0]
    assert recorded.taxonomy_status == "classifying"
    assert recorded.category_id == ""
    assert recorded.research_theme_id is None
    assert recorded.status == "pending"
    assert recorded.taxonomy_decision_id
    audit_path = tmp_path / "taxonomy-workflows" / "BE" / f"{recorded.taxonomy_decision_id}.json"
    payload = json.loads(audit_path.read_text(encoding="utf-8"))
    assert payload["status"] == "classifying"
    assert payload["outcome"] == "remain_pending"


def test_provider_can_retry_a_previous_no_provider_decision(
    tmp_path: Path,
    monkeypatch,
) -> None:
    watchlist = WatchlistStore(tmp_path)
    item = watchlist.add(
        SecuritySearchResult(
            ticker="GOOGL",
            name="Alphabet Inc Class A",
            exchange="NASDAQ",
            bloomberg_ticker="GOOGL US Equity",
            figi="",
        )
    )
    manager = TaxonomyWorkflowManager(
        tmp_path,
        watchlist,
        ContentAddressedArtifactStore(tmp_path / "artifacts"),
    )
    manager.record_pending(item, provider_available=False)
    unavailable = watchlist.items()[0]
    assert unavailable.taxonomy_status == "unclassified"
    assert unavailable.taxonomy_version is None

    class _AvailableProvider:
        fake = False
        name = "opencode"
        model = "deepseek-v4-flash"
        api_key = "test"
        base_url = "https://example.test/v1"

    class _Judge:
        def __init__(self, _provider: object) -> None:
            pass

        def __call__(self, stage: str, role: str, _prompt: str, _payload: object) -> dict:
            if stage == "candidate-proposal":
                return {
                    "verdict": "propose",
                    "themeId": "digital-advertising-platforms",
                    "labelZh": "数字广告平台",
                    "labelEn": "Digital advertising platforms",
                    "descriptionZh": "以数字广告和搜索分发为核心的全球平台。",
                    "descriptionEn": "Global platforms centered on digital advertising and search distribution.",
                    "inclusionCriteria": ["Material digital-advertising platform revenue"],
                    "exclusionCriteria": ["Advertising agencies without a scaled platform"],
                    "confidence": 0.94,
                }
            if stage == "candidate-critique":
                return {"verdict": "accept", "confidence": 0.9}
            if stage == "admission":
                return {"verdict": "create_new", "confidence": 0.9}
            return {"verdict": "no_match", "confidence": 0.9}

    import trading_max_api.taxonomy_workflow as workflow_module

    monkeypatch.setattr(workflow_module, "ConfiguredTaxonomyJudge", _Judge)
    manager.execute(
        {
            "snapshotRunId": "research-20260823",
            "dataAsOf": "2026-08-23",
            "instruments": [{"ticker": "GOOGL", "name": "Alphabet Inc Class A"}],
        },
        _AvailableProvider(),
    )

    assigned = watchlist.items()[0]
    assert assigned.taxonomy_status == "assigned"
    assert assigned.category_id == "digital-advertising-platforms"
    assert assigned.taxonomy_version == 2


def test_taxonomy_3_2_3_shares_single_minute_turn_and_aborts_cleanly_on_limit_refusals(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    import httpx2
    from trading_max.infrastructure import SqliteDatabase
    from trading_max.llm import REMOTE_BASE_URLS, spend
    from trading_max.llm import model as llm_model
    from trading_max.llm.spend import (
        CIRCUIT_OPEN_SECONDS,
        RATE_WINDOW_SECONDS,
        Attempt,
        acquire_turn,
        release_turn,
    )
    from trading_max.synthesis.providers.model import ModelProvider

    now = [datetime(2026, 12, 17, 12, 0, tzinfo=UTC)]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)

    def sse_json(payload: dict) -> bytes:
        text = json.dumps(payload, ensure_ascii=False)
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
                "delta": text,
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
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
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
                            "content": [{"type": "output_text", "text": text, "annotations": []}],
                        }
                    ],
                    "incomplete_details": None,
                    "usage": {
                        "input_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 6,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 16,
                    },
                },
                "sequence_number": 5,
            },
        ]
        return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()

    replies = [
        {"verdict": "no_match", "confidence": 0.9, "rationale": "fit"},
        {"verdict": "no_match", "confidence": 0.9, "rationale": "boundary"},
        {"verdict": "no_match", "confidence": 0.9, "rationale": "counterexample"},
        {
            "verdict": "propose",
            "themeId": "digital-advertising-platforms",
            "labelZh": "数字广告平台",
            "labelEn": "Digital advertising platforms",
            "descriptionZh": "以数字广告和搜索分发为核心的全球平台。",
            "descriptionEn": "Global platforms centered on digital advertising and search distribution.",
            "inclusionCriteria": ["Material digital-advertising platform revenue"],
            "exclusionCriteria": ["Advertising agencies without a scaled platform"],
            "confidence": 0.94,
            "rationale": "propose",
        },
        {"verdict": "accept", "confidence": 0.92, "rationale": "critic"},
        {"verdict": "create_new", "confidence": 0.93, "rationale": "stability"},
        {"verdict": "create_new", "confidence": 0.91, "rationale": "novelty"},
        {"verdict": "create_new", "confidence": 0.95, "rationale": "utility"},
    ]

    db = SqliteDatabase(tmp_path / "trading_max.db")
    provider = ModelProvider(
        api_key="synthetic-secret",
        model="gpt-6-luna",
        provider_name="openai",
        base_url=REMOTE_BASE_URLS["openai"],
        max_attempts=1,
    )
    provider.connection = replace(provider.connection, database=db)

    call_idx = [0]
    before_seventh = [None]

    def handler(_request):
        idx = call_idx[0]
        call_idx[0] += 1
        body = sse_json(replies[idx % len(replies)])
        if idx == 5 and before_seventh[0] is not None:
            before_seventh[0]()
        return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))

    watchlist = WatchlistStore(tmp_path)
    item = watchlist.add(
        SecuritySearchResult(
            ticker="GOOGL",
            name="Alphabet Inc Class A",
            exchange="NASDAQ",
            bloomberg_ticker="GOOGL US Equity",
            figi="",
        )
    )
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    manager = TaxonomyWorkflowManager(tmp_path, watchlist, artifacts)
    manager.record_pending(item, provider_available=True)
    initial_decision_id = watchlist.items()[0].taxonomy_decision_id
    context = {
        "snapshotRunId": "research-20261217",
        "dataAsOf": "2026-12-17",
        "instruments": [{"ticker": "GOOGL", "name": "Alphabet Inc Class A"}],
    }

    for _ in range(6):
        release_turn(db, acquire_turn(db, "openai"))
    assert manager.execute(context, provider) == []
    assert call_idx[0] == 0
    assert watchlist.items()[0].taxonomy_status == "classifying"
    assert watchlist.items()[0].taxonomy_decision_id == initial_decision_id

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    held: list[int] = []
    before_seventh[0] = lambda: held.extend(acquire_turn(db, "openai") for _ in range(2))
    assert manager.execute(context, provider) == []
    assert call_idx[0] == 6
    assert watchlist.items()[0].taxonomy_status == "classifying"
    assert watchlist.items()[0].taxonomy_decision_id == initial_decision_id
    for tid in held:
        release_turn(db, tid)

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    call_idx[0] = 0

    def trip_circuit():
        for _ in range(3):
            att = Attempt(db, "openai", "gpt-6-luna")
            att.reserve(b'{"max_output_tokens":32}')
            att.finish(rejected=True, transient=True)

    before_seventh[0] = trip_circuit
    assert manager.execute(context, provider) == []
    assert call_idx[0] == 6
    assert watchlist.items()[0].taxonomy_status == "classifying"
    assert watchlist.items()[0].taxonomy_decision_id == initial_decision_id

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + RATE_WINDOW_SECONDS + 1)

    def set_budget(daily=None, monthly=None):
        with db.transaction() as conn:
            conn.execute(
                "UPDATE llm_route_policy SET daily_limit_cents=?, monthly_limit_cents=?",
                (daily, monthly),
            )

    for limits in ((0, None), (None, 0)):
        before_seventh[0] = lambda limits=limits: set_budget(*limits)
        for expected_requests in (6, 0):
            call_idx[0] = 0
            assert manager.execute(context, provider) == []
            assert call_idx[0] == expected_requests
            assert watchlist.items()[0].taxonomy_status == "classifying"
            assert watchlist.items()[0].taxonomy_decision_id == initial_decision_id
        set_budget()

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    call_idx[0] = 0
    before_seventh[0] = None
    for _ in range(5):
        release_turn(db, acquire_turn(db, "openai"))
    artifact_ids = manager.execute(context, provider)
    assert len(artifact_ids) == 1
    assert call_idx[0] == 8
    assigned = watchlist.items()[0]
    assert assigned.taxonomy_status == "assigned"
    assert assigned.category_id == "digital-advertising-platforms"
    assert manager.execute(context, provider) == []
    assert call_idx[0] == 8
    with db.read() as conn:
        recent = conn.execute(
            "SELECT count(*) FROM model_turns WHERE started_at > ?",
            (now[0].timestamp() - RATE_WINDOW_SECONDS,),
        ).fetchone()[0]
        assert recent == 6
    db.close()


def test_manual_review_is_not_retried(tmp_path: Path, seed_watchlist) -> None:
    from unittest.mock import Mock

    watchlist = WatchlistStore(tmp_path)
    seed_watchlist(watchlist, "BE")
    manager = TaxonomyWorkflowManager(
        tmp_path, watchlist, ContentAddressedArtifactStore(tmp_path / "artifacts")
    )
    provider = Mock(fake=False)
    provider.json.return_value = {"verdict": "manual_review", "confidence": 0.9}
    assert len(manager.execute({}, provider)) == 1
    reviewed = watchlist.items()[0]
    assert reviewed.taxonomy_status == "needs-review"
    provider.json.assert_called()
    provider.json.reset_mock()
    assert manager.execute({}, provider) == []
    provider.json.assert_not_called()
    assert watchlist.items()[0].taxonomy_decision_id == reviewed.taxonomy_decision_id
