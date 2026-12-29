from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max.application.account_selection import SELECTION_KEY
from trading_max.application.broker_stages import broker_snapshot_key
from trading_max.domain import ArtifactQuality
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.freshness import evaluate_runtime_freshness

SLOT = datetime(2026, 12, 27, 22, 30, tzinfo=UTC)
PRIOR = SLOT - timedelta(days=1) + timedelta(minutes=2)
LIVE = datetime(2026, 12, 28, 9, tzinfo=UTC)


def _report(store, profiles):
    report = evaluate_runtime_freshness(
        store=store,
        latest=store.latest_manifest(),
        settings=Settings(data_root=store.data_root, intraday_enabled=True, research_enabled=True),
        scheduler=SimpleNamespace(last_job=SimpleNamespace(status="failed", scheduled_for=SLOT)),
        broker_profiles=profiles,
        now=LIVE + timedelta(minutes=5),
        redact_private=False,
    )
    return {source.source_id: source for source in report.sources}


def test_reconciliation_survives_live_and_performance_refresh_until_each_account_syncs(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path)
    put = store.immutable_artifacts.put_json
    profiles = ("invest", "isa")

    def full(profile, when):
        return put(
            key=broker_snapshot_key(profile, intraday=False),
            kind="broker_snapshot",
            payload={"profile": profile, "fetched_at": when.isoformat()},
            quality=ArtifactQuality(status="verified"),
        )

    refs = {profile: full(profile, PRIOR) for profile in profiles}

    def publish(scope):
        store.immutable_snapshots.publish(scope=scope, source="synthetic", artifacts=refs.values())
        return _report(store, profiles)

    assert publish("all")["broker_reconciliation"].status == "stale"
    current = {"accounts": {code: {"fetched_at": LIVE.isoformat()} for code in ("A", "B")}}
    refs["live"] = put(key="account/intraday/broker_values.json", payload=current)
    assert publish("intraday")["broker_reconciliation"].status == "stale"
    refs["metrics"] = put(key="account/broker_snapshot_metrics.json", payload=current)
    sources = publish("performance")
    assert sources["broker_live"].status == "fresh"
    assert sources["broker_live"].last_success_at == LIVE
    assert sources["broker_reconciliation"].status == "stale"
    assert sources["broker_reconciliation"].last_success_at == PRIOR

    refs["invest"] = full("invest", LIVE)
    partial = publish("accounts")["broker_reconciliation"]
    assert partial.status == "partial"
    assert partial.last_success_at == PRIOR
    assert {line.key: line.last_success_at for line in partial.lines} == {
        "invest": LIVE,
        "isa": PRIOR,
    }

    refs["isa"] = full("isa", LIVE)
    recovered = publish("accounts")["broker_reconciliation"]
    assert recovered.status == "fresh"
    assert recovered.last_success_at == LIVE


@pytest.mark.parametrize("evidence", ["missing", "unverified", "undated"])
def test_summary_alone_cannot_prove_a_complete_sync(tmp_path: Path, evidence: str) -> None:
    store = ArtifactStore(tmp_path)
    put = store.immutable_artifacts.put_json
    metrics = put(
        key="account/broker_snapshot_metrics.json",
        payload={"accounts": {"A": {"fetched_at": LIVE.isoformat()}}},
    )
    artifacts = [metrics]
    if evidence != "missing":
        artifacts.append(
            put(
                key=broker_snapshot_key("invest", intraday=False),
                kind="broker_snapshot",
                payload={} if evidence == "undated" else {"fetched_at": LIVE.isoformat()},
                quality=ArtifactQuality(
                    status="unverified" if evidence == "unverified" else "verified"
                ),
            )
        )
    store.immutable_snapshots.publish(scope="all", source="synthetic", artifacts=artifacts)
    source = _report(store, ("invest",))["broker_reconciliation"]
    assert source.last_success_at is None
    assert source.status == "never_succeeded"


def test_first_partial_sync_keeps_failed_profile_in_reconciliation(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    put = store.immutable_artifacts.put_json
    selection = put(
        key=SELECTION_KEY,
        payload={"profiles": ["invest"], "sync_errors": {"isa": "broker.sync_failed"}},
    )
    full = put(
        key=broker_snapshot_key("invest", intraday=False),
        payload={"profile": "invest", "fetched_at": LIVE.isoformat()},
    )
    store.immutable_snapshots.publish(
        scope="accounts", source="synthetic", artifacts=[selection, full]
    )
    source = _report(store, None)["broker_reconciliation"]
    assert source.status == "partial"
    assert source.last_success_at is None
    assert {line.key: line.status for line in source.lines} == {
        "invest": "fresh",
        "isa": "never_succeeded",
    }
    assert _report(store, ("invest",))["broker_reconciliation"].status == "fresh"
