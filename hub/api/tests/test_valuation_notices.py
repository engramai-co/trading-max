from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.evidence_notices import EvidenceNoticeStore
from trading_max_api.models import SecuritySearchResult
from trading_max_api.research import ResearchLedger
from trading_max_api.research_journal import ResearchJournalStore
from trading_max_api.routes import (
    research,
    valuation_draft,
    valuation_maintenance,
    valuation_notices,
)
from trading_max_api.valuation_assumptions import ValuationAssumptionsStore
from trading_max_api.valuation_drafts import ValuationDraftStore
from trading_max_api.watchlist import WatchlistStore

from .test_valuation_draft import HEADERS, PATH, inputs
from .test_valuation_evidence import AS_OF, MATURE, _publish
from .test_valuation_maintenance import REVIEW, Archive, next_report, save

NOTICES = "/v1/valuation/evidence-notices"
REFERENCE = {
    "metric": "revenueGrowth",
    "scenario": "base",
    "period": "2027-12-31",
    "asOf": AS_OF.isoformat(),
    "value": 0.15,
    "source": "yahoo-finance-consensus",
    "adjustment": 0,
}


@pytest.fixture
def desk(tmp_path):
    app = FastAPI()
    for module in (research, valuation_draft, valuation_maintenance, valuation_notices):
        app.include_router(module.router)
    state = app.state
    state.store = ArtifactStore(tmp_path)
    _publish(state.store, MATURE)
    watchlist = WatchlistStore(tmp_path)
    watchlist.add(
        SecuritySearchResult(
            ticker="SYNM", name="Synthetic Mature", exchange="NYSE", bloomberg_ticker="", figi=""
        )
    )
    state.settings = SimpleNamespace(api_token="synthetic")
    state.research = ResearchLedger(state.store, watchlist)
    state.research_journal = ResearchJournalStore(tmp_path)
    state.valuation_drafts = ValuationDraftStore(tmp_path)
    state.valuation_assumptions = ValuationAssumptionsStore(tmp_path)
    state.estimate_history = Archive()
    state.evidence_notices = EvidenceNoticeStore(tmp_path)
    switch = SimpleNamespace(evidence_notices_enabled=False)
    state.settings_repository = SimpleNamespace(get_automation_preferences=lambda: switch)
    bound = []

    async def bind(_tier):
        bound.append(True)
        raise AssertionError("a notice never contacts a model")

    state.assistant = SimpleNamespace(bind_model=bind)
    with TestClient(app, headers=HEADERS) as client:
        yield client, state, switch, bound


def notices(client):
    response = client.get(NOTICES)
    assert response.status_code == 200, response.text
    return response.json()


def test_notices_are_off_by_default_and_compare_nothing(desk):
    client, state, _, _ = desk
    view, body = inputs(client)
    save(client, view, body["scenarios"])
    _publish(state.store, MATURE, inject=next_report)

    def unexpected(*_):
        raise AssertionError("nothing is read while notices are off")

    state.research_journal.latest_models = unexpected
    assert notices(client) == {"enabled": False, "runId": None, "notices": []}


def test_new_evidence_is_announced_once_and_never_drafts_or_saves(desk):
    client, state, switch, bound = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    state.estimate_history.add(AS_OF, 2.5)
    journal = save(client, view, body["scenarios"], references=[REFERENCE])
    model_id = journal["models"][0]["id"]
    assert notices(client)["notices"] == []

    state.estimate_history.add(datetime.now(UTC), 2.7)
    restated = replace(MATURE, restated=True)
    _publish(state.store, restated, inject=next_report)
    [notice] = notices(client)["notices"]
    assert (notice["ticker"], notice["modelId"]) == ("SYNM", model_id)
    items = {(item["kind"], item.get("metric")): item for item in notice["items"]}
    assert set(items) == {
        ("statements", None),
        ("restatement", None),
        ("estimate", "consensusEps"),
        ("estimate", "consensusRevenueGrowth"),
    }
    assert items["statements", None]["periodId"] == "ttm:2026-03-31"
    assert items["restatement", None]["periodId"] == "ttm:2025-12-31"
    eps = items["estimate", "consensusEps"]
    assert (eps["saved"], eps["current"], eps["currency"]) == (2.5, 2.7, "USD")
    growth = items["estimate", "consensusRevenueGrowth"]
    assert (growth["saved"], growth["current"]) == (0.15, 0.31)
    assert notices(client)["notices"] == [notice]
    view, body = inputs(client)
    shown = client.post(
        REVIEW, json={"modelId": model_id, "horizon": 5, "scenarios": body["scenarios"]}
    )
    assert sorted(shown.json()["evidenceKeys"]) == sorted(item["key"] for item in notice["items"])
    (state.research_journal.root / "unreadable.json").write_text("{")
    assert notices(client)["notices"] == [notice]

    keys = [item["key"] for item in notice["items"]]
    opened = client.post(NOTICES + "/SYNM/seen", json={"modelId": model_id, "keys": keys})
    assert opened.status_code == 200, opened.text
    assert opened.json()["notices"] == []
    _publish(state.store, restated, inject=next_report)
    assert notices(client)["notices"] == []

    state.estimate_history.add(datetime.now(UTC), 2.95)
    _publish(state.store, restated, inject=next_report)
    [later] = notices(client)["notices"]
    assert [(i["kind"], i["saved"], i["current"]) for i in later["items"]] == [
        ("estimate", 2.5, 2.95)
    ]
    assert client.get(PATH + "/journal").json()["models"] == journal["models"]
    assert not list(state.valuation_drafts.root.glob("*.json")) and not bound


@pytest.mark.parametrize("failure", [OSError("offline"), HTTPException(status_code=503)])
def test_one_failed_comparison_is_retried_without_losing_other_notices(desk, monkeypatch, failure):
    client, state, switch, _ = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    save(client, view, body["scenarios"])
    _publish(state.store, MATURE, inject=next_report)
    saved = state.research_journal.latest_model("SYNM")
    state.research_journal.latest_models = lambda: [("OTHER", saved), ("SYNM", saved)]
    preview = valuation_notices.family_valuation_preview
    calls = []

    def compare(ticker, *args, **kwargs):
        calls.append(ticker)
        if ticker == "OTHER" and calls.count(ticker) == 1:
            raise failure
        return preview("SYNM", *args, **kwargs)

    monkeypatch.setattr(valuation_notices, "family_valuation_preview", compare)
    [healthy] = notices(client)["notices"]
    assert healthy["ticker"] == "SYNM"
    assert [n["ticker"] for n in notices(client)["notices"]] == ["OTHER", "SYNM"]
    assert calls == ["OTHER", "SYNM", "OTHER"]


def test_uncomparable_model_is_cached_for_the_snapshot(desk, monkeypatch):
    client, _, switch, _ = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    save(client, view, body["scenarios"])
    calls = []

    def uncomparable(ticker, *args, **kwargs):
        calls.append(ticker)
        raise HTTPException(status_code=422)

    monkeypatch.setattr(valuation_notices, "family_valuation_preview", uncomparable)
    assert notices(client)["notices"] == []
    assert notices(client)["notices"] == []
    assert calls == ["SYNM"]


def test_comparison_does_not_hide_programming_errors(desk, monkeypatch):
    client, _, switch, _ = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    save(client, view, body["scenarios"])

    def broken(*args, **kwargs):
        raise AssertionError("broken comparison")

    monkeypatch.setattr(valuation_notices, "family_valuation_preview", broken)
    with pytest.raises(AssertionError, match="broken comparison"):
        notices(client)


def test_only_the_newest_version_carries_a_notice(desk):
    client, state, switch, _ = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    first = save(client, view, body["scenarios"])["models"][0]["id"]
    _publish(state.store, MATURE, inject=next_report)
    [notice] = notices(client)["notices"]
    assert notice["modelId"] == first
    view, body = inputs(client)
    second = save(client, view, body["scenarios"])["models"][0]["id"]
    assert second != first and notices(client)["notices"] == []
    key = notice["items"][0]["key"]
    stale = client.post(NOTICES + "/SYNM/seen", json={"modelId": first, "keys": [key]})
    assert (stale.status_code, stale.json()["detail"]) == (409, "research-model-not-latest")


def test_a_new_version_records_the_consensus_it_was_saved_against(desk):
    client, state, switch, _ = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    first = save(client, view, body["scenarios"], references=[REFERENCE])["models"][0]
    assert [(c["metric"], c["periodEnd"], c["value"]) for c in first["consensus"]] == [
        ("consensusRevenueGrowth", "2027-12-31", 0.15)
    ]
    _publish(state.store, MATURE, inject=next_report)
    [notice] = notices(client)["notices"]
    assert "consensusRevenueGrowth:2027-12-31::8" in [item["key"] for item in notice["items"]]
    view, body = inputs(client)
    assert [(ref["source"], ref["value"]) for ref in view["references"]] == [
        ("yahoo-finance-consensus", 0.15)
    ]
    second = save(client, view, body["scenarios"], references=view["references"])["models"][0]
    assert [(c["periodEnd"], c["value"]) for c in second["consensus"]] == [("2027-12-31", 0.31)]
    assert notices(client)["notices"] == []
    review = client.post(
        REVIEW, json={"modelId": second["id"], "horizon": 5, "scenarios": body["scenarios"]}
    ).json()
    assert review["estimates"] == [] and review["evidenceKeys"] == []


def test_a_version_saved_before_baselines_compares_with_its_references(desk):
    client, state, switch, _ = desk
    switch.evidence_notices_enabled = True
    view, body = inputs(client)
    save(client, view, body["scenarios"], references=[REFERENCE])
    journal = state.research_journal.load("SYNM")
    journal.models[0].consensus = None
    state.research_journal._save(journal)
    assert '"consensus":' not in state.research_journal._path("SYNM").read_text()
    _publish(state.store, MATURE, inject=next_report)
    [notice] = notices(client)["notices"]
    assert [
        (item["saved"], item["current"])
        for item in notice["items"]
        if item["metric"] == "consensusRevenueGrowth"
    ] == [(0.15, 0.31)]


def test_an_older_period_after_an_incomplete_publication_is_not_a_new_report(desk):
    client, state, switch, _ = desk
    switch.evidence_notices_enabled = True
    _publish(state.store, MATURE, inject=next_report)
    view, body = inputs(client)
    assert view["basis"]["periodId"] == "ttm:2026-03-31"
    model_id = save(client, view, body["scenarios"])["models"][0]["id"]

    def without_the_new_quarter(batches):
        analyst = batches["research/analyst.json"]["rows"][0]["analyst"]
        analyst["revenueEstimate"][0]["growth"] = 0.31

    _publish(state.store, MATURE, inject=without_the_new_quarter)
    assert notices(client)["notices"] == []
    view, body = inputs(client)
    review = client.post(
        REVIEW, json={"modelId": model_id, "horizon": 5, "scenarios": body["scenarios"]}
    ).json()
    assert review["current"]["periodId"] == "ttm:2025-12-31"
    assert review["newStatements"] is False and review["evidenceKeys"] == []


def test_review_finds_the_version_saved_by_the_end_of_a_decision_day(desk):
    client, state, _, _ = desk
    view, body = inputs(client)
    save(client, view, body["scenarios"])
    body["scenarios"]["base"]["revenueCagr"] += 0.02
    save(client, view, body["scenarios"])
    store = state.research_journal
    journal = store.load("SYNM")
    newer, older = journal.models
    older.saved_at = datetime(2026, 8, 3, 22, 30, tzinfo=UTC)
    newer.saved_at = datetime(2026, 8, 5, 0, 15, tzinfo=UTC)
    store._save(journal)

    def at(day):
        response = client.get(PATH + "/models/as-of", params={"day": day})
        assert response.status_code == 200, response.text
        return response.json()["model"]

    assert at("2026-08-02") is None
    assert at("2026-08-03")["id"] == older.id
    assert at("2026-08-04")["id"] == older.id
    version = at("2026-08-05")
    assert (version["id"], version["family"], version["horizon"], version["currency"]) == (
        newer.id,
        "cash-flow",
        5,
        "USD",
    )
    assert client.get(PATH + "/models/as-of", params={"day": "3 Aug"}).status_code == 422
