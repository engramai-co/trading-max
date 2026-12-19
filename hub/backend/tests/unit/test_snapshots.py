import json
from pathlib import Path

import pytest
from trading_max.application import StageContext
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.domain import ArtifactQuality
from trading_max.infrastructure import SnapshotIntegrityError, SnapshotStore


def test_snapshot_store_publishes_complete_content_addressed_run(
    tmp_path: Path,
) -> None:
    store = SnapshotStore(tmp_path / "state")
    artifact = store.artifacts.put_json(
        key="research/technical.json",
        payload={"ticker": "TSM", "score": 74},
        kind="technical",
        producer_version="technical-v1",
        quality=ArtifactQuality(status="verified", coverage="full"),
    )

    published = store.publish(
        scope="research",
        source="test",
        artifacts=[artifact],
    )

    loaded = store.latest()
    assert loaded is not None
    assert loaded.manifest.run_id == published.manifest.run_id
    assert loaded.manifest.artifacts[0].artifact_id == artifact.ref.artifact_id
    assert store.artifacts.get_json(artifact.ref.artifact_id).payload == {
        "ticker": "TSM",
        "score": 74,
    }


@pytest.mark.parametrize("verify_artifacts", [True, False])
def test_snapshot_store_rejects_a_tampered_latest_manifest(
    tmp_path: Path, verify_artifacts: bool
) -> None:
    store = SnapshotStore(tmp_path / "state")
    artifact = store.artifacts.put_json(
        key="account/snapshot.json",
        payload={"ok": True},
    )
    store.publish(scope="accounts", source="test", artifacts=[artifact])
    manifest_path = next((tmp_path / "state" / "snapshots").glob("*/manifest.json"))
    manifest_path.write_text("{}\n", encoding="utf-8")

    with pytest.raises(SnapshotIntegrityError):
        store.latest(verify_artifacts=verify_artifacts)


def test_metadata_only_latest_keeps_pointer_validation_and_default_payload_checks(tmp_path):
    store = SnapshotStore(tmp_path / "state")
    item = store.artifacts.put_json(key="account/snapshot.json", payload={"value": 42})
    published = store.publish(scope="accounts", source="fixture", artifacts=[item])
    store.artifacts.path_for(item.ref.artifact_id).unlink()
    assert store.latest(verify_artifacts=False).manifest == published.manifest
    with pytest.raises(SnapshotIntegrityError):
        store.latest()
    pointer = json.loads(store.latest_path.read_text())
    pointer["manifest_sha256"] = "0" * 64
    store.latest_path.write_text(json.dumps(pointer))
    with pytest.raises(SnapshotIntegrityError, match="digest mismatch"):
        store.latest(verify_artifacts=False)


def test_partial_snapshot_publish_preserves_previous_artifacts(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path / "state")
    account = store.artifacts.put_json(
        key="account/invest.json",
        payload={"value": 1},
    )
    technical = store.artifacts.put_json(
        key="research/technical.json",
        payload={"value": 2},
    )
    store.publish(scope="all", source="first", artifacts=[account])
    previous = store.latest()
    assert previous is not None
    refs = {ref.key: ref for ref in previous.manifest.artifacts}
    refs[technical.ref.key] = technical.ref
    published = store.publish(
        scope="research",
        source="partial",
        artifacts=list(refs.values()),
    )

    assert {ref.key for ref in published.manifest.artifacts} == {
        "account/invest.json",
        "research/technical.json",
    }


def test_partial_research_publish_merges_unrefreshed_rows(
    tmp_path: Path,
) -> None:
    store = SnapshotStore(tmp_path / "state")
    technical_old = store.artifacts.put_json(
        key="research/technical.json",
        payload={
            "tickers": ["TSM", "NVDA", "BE"],
            "rows": [
                {"ticker": "TSM", "score": 74},
                {"ticker": "NVDA", "score": 61},
                {"ticker": "BE", "score": 47},
            ],
        },
        kind="technical",
        producer_version="technical-v4",
    )
    store.publish(
        scope="research",
        source="full",
        artifacts=[technical_old],
    )

    stage = TypedPublishSnapshotStage(store.artifacts, store)
    technical_new = store.artifacts.put_json(
        key="research/technical.json",
        payload={
            "tickers": ["BE"],
            "rows": [{"ticker": "BE", "score": 52}],
        },
        kind="technical",
        producer_version="technical-v4",
    )
    stage.run(
        StageContext(
            job_id="be-job",
            scope="research",
            tickers=("BE",),
            upstream_artifact_ids=(technical_new.ref.artifact_id,),
        )
    )

    latest = store.latest()
    assert latest is not None
    ref = next(ref for ref in latest.manifest.artifacts if ref.key == "research/technical.json")
    payload = store.artifacts.get_json(ref.artifact_id).payload
    assert {row["ticker"] for row in payload["rows"]} == {"TSM", "NVDA", "BE"}
    assert next(row for row in payload["rows"] if row["ticker"] == "BE")["score"] == 52
    assert payload["tickers"] == ["TSM", "NVDA", "BE"]
    assert ref.dependency_artifact_ids == [
        technical_old.ref.artifact_id,
        technical_new.ref.artifact_id,
    ]


def test_partial_research_publish_merges_market_snapshot_nested_rows(
    tmp_path: Path,
) -> None:
    store = SnapshotStore(tmp_path / "state")
    market_old = store.artifacts.put_json(
        key="research/market_snapshot.json",
        payload={
            "tickers": ["TSM", "BE", "FUND.L"],
            "equity_tickers": ["TSM", "BE"],
            "fund_listings": {"FUND.L": {"mic": "XLON"}},
            "technical": {
                "tickers": ["TSM", "BE"],
                "rows": [
                    {"ticker": "TSM", "score": 74},
                    {"ticker": "BE", "score": 47},
                ],
            },
            "options": {
                "tickers": ["TSM", "BE"],
                "rows": [
                    {"ticker": "TSM", "walls": 1},
                    {"ticker": "BE", "walls": 2},
                ],
            },
        },
        kind="market",
        producer_version="market-snapshot-v3",
    )
    store.publish(scope="research", source="full", artifacts=[market_old])

    stage = TypedPublishSnapshotStage(store.artifacts, store)
    market_new = store.artifacts.put_json(
        key="research/market_snapshot.json",
        payload={
            "tickers": ["BE"],
            "equity_tickers": [],
            "fund_listings": {"BE": {"mic": ""}},
            "technical": {
                "tickers": ["BE"],
                "rows": [{"ticker": "BE", "score": 52}],
            },
            "options": {
                "tickers": ["BE"],
                "rows": [{"ticker": "BE", "walls": 9}],
            },
        },
        kind="market",
        producer_version="market-snapshot-v3",
    )
    stage.run(
        StageContext(
            job_id="be-job",
            scope="research",
            tickers=("BE",),
            upstream_artifact_ids=(market_new.ref.artifact_id,),
        )
    )

    latest = store.latest()
    assert latest is not None
    ref = next(
        ref for ref in latest.manifest.artifacts if ref.key == "research/market_snapshot.json"
    )
    payload = store.artifacts.get_json(ref.artifact_id).payload
    assert {row["ticker"] for row in payload["technical"]["rows"]} == {"TSM", "BE"}
    assert {row["ticker"] for row in payload["options"]["rows"]} == {"TSM", "BE"}
    assert payload["tickers"] == ["TSM", "BE", "FUND.L"]
    assert payload["equity_tickers"] == ["TSM"]
    assert payload["fund_listings"] == {"FUND.L": {"mic": "XLON"}, "BE": {"mic": ""}}


def test_intraday_snapshot_does_not_invoke_synthesis_callback(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path / "state")
    artifact = store.artifacts.put_json(
        key="account/nav/intraday_anchors.json",
        payload={"points": []},
    )
    callbacks: list[str] = []
    stage = TypedPublishSnapshotStage(
        store.artifacts,
        store,
        lambda _snapshot, trigger: callbacks.append(trigger),
    )
    stage.run(
        StageContext(
            job_id="intraday-job",
            scope="intraday",
            trigger="intraday",
            upstream_artifact_ids=(artifact.ref.artifact_id,),
        )
    )
    assert callbacks == []


def test_abandoned_manifest_is_hidden_from_snapshot_history(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    artifact = store.artifacts.put_json(key="fixture.json", payload={"ok": True})
    previous = store.publish(scope="accounts", source="previous", artifacts=[artifact])
    pointer = store.latest_path.read_bytes()
    abandoned = store.publish(scope="intraday", source="abandoned", artifacts=[artifact])
    abandoned.path.with_name(".pending-publication").touch()
    store.latest_path.write_bytes(pointer)

    assert [snapshot.manifest.run_id for snapshot in store.list()] == [previous.manifest.run_id]
    with pytest.raises(FileNotFoundError):
        store.load(abandoned.manifest.run_id)


def test_collect_artifact_ids_streams_deduplicates_and_hides_abandoned_manifests(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from trading_max.infrastructure import ContentAddressedArtifactStore

    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts", storage_mode="compressed")
    store = SnapshotStore(tmp_path, artifacts=artifacts)

    raw_ref = artifacts.put_json(
        key="raw/trading212/invest.json",
        payload={"ok": 1},
        as_of="2026-01-09",
    ).ref
    no_as_of_ref = artifacts.put_json(
        key="account/invest.json",
        payload={"ok": 2},
    ).ref
    unrelated_ref = artifacts.put_json(
        key="research/other.json",
        payload={"ok": 3},
        as_of="2026-01-09",
    ).ref
    abandoned_ref = artifacts.put_json(
        key="raw/trading212/invest.json",
        payload={"ok": "abandoned"},
        as_of="2026-01-09",
    ).ref

    t1 = datetime(2026, 1, 9, 20, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 10, 20, 0, tzinfo=UTC)
    store.publish(
        scope="accounts",
        source="run-1",
        artifacts=[raw_ref, no_as_of_ref, unrelated_ref],
        created_at=t1,
    )
    store.publish(
        scope="accounts",
        source="run-2",
        artifacts=[raw_ref, unrelated_ref],
        created_at=t2,
    )
    pointer = store.latest_path.read_bytes()
    abandoned = store.publish(
        scope="accounts",
        source="abandoned",
        artifacts=[abandoned_ref],
        created_at=t2,
    )
    abandoned.path.with_name(".pending-publication").touch()
    store.latest_path.write_bytes(pointer)

    corrupt_dir = store.snapshots_root / "20260111T000000-000000Z-corrupt"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "manifest.json").write_bytes(b"{not-valid-json")

    collected = store.collect_artifact_ids(
        dates_by_key={
            "raw/trading212/invest.json": {"2026-01-09"},
            "account/invest.json": {"2026-01-09"},
        }
    )
    assert collected == {
        ("raw/trading212/invest.json", "2026-01-09"): [raw_ref.artifact_id],
        ("account/invest.json", "2026-01-09"): [no_as_of_ref.artifact_id],
    }


def test_collect_artifact_ids_propagates_permission_error_on_unreadable_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from trading_max.infrastructure import ContentAddressedArtifactStore

    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    store = SnapshotStore(tmp_path, artifacts=artifacts)
    raw_ref = artifacts.put_json(
        key="raw/trading212/invest.json",
        payload={"ok": 1},
        as_of="2026-01-09",
    ).ref
    stored = store.publish(
        scope="accounts",
        source="run-1",
        artifacts=[raw_ref],
        created_at=datetime(2026, 1, 9, 20, 0, tzinfo=UTC),
    )

    orig_read_bytes = Path.read_bytes

    def blocked_read_bytes(self: Path) -> bytes:
        if self == stored.path:
            raise PermissionError("unreadable archive manifest")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", blocked_read_bytes)
    with pytest.raises(PermissionError, match="unreadable archive manifest"):
        store.collect_artifact_ids(dates_by_key={"raw/trading212/invest.json": {"2026-01-09"}})


def test_publication_callback_failure_is_reported_without_rolling_back(tmp_path, caplog):
    store = SnapshotStore(tmp_path)
    artifact = store.artifacts.put_json(key="fixture.json", payload={"ok": True})

    def fail(snapshot, trigger):
        raise RuntimeError("synthetic-secret")

    result = TypedPublishSnapshotStage(store.artifacts, store, fail).run(
        StageContext(
            job_id="job", scope="accounts", upstream_artifact_ids=(artifact.ref.artifact_id,)
        )
    )

    assert store.latest().manifest.run_id == result.metadata["snapshot_run_id"]
    assert "Snapshot publication callback failed" in caplog.text
    assert "synthetic-secret" not in caplog.text


@pytest.mark.parametrize(
    "damage", ["pointer", "manifest", "artifact", "intent", "superseded", "job", "receipt", "wal"]
)
def test_offline_repair_requires_same_generation_evidence(tmp_path, damage):
    from datetime import UTC, datetime

    from trading_max.cli import main
    from trading_max.infrastructure import SqliteDatabase, SqliteJobQueue

    store = SnapshotStore(tmp_path)
    queue = SqliteJobQueue(SqliteDatabase(tmp_path / "trading_max.db"))
    runs = []
    for job_id, year in (("first", 2026), ("second", 2025)):
        queue.enqueue("research", job_id=job_id)
        assert queue.claim("worker", lease_seconds=60)
        item = store.artifacts.put_json(key="research/test.json", payload={"job": job_id})
        snapshot = store.publish(
            scope="research",
            source=f"on_demand:{job_id}",
            artifacts=[item],
            created_at=datetime(year, 1, 1, tzinfo=UTC),
            prepare=lambda run_id, job_id=job_id: queue.prepare_publication(
                job_id, "worker", run_id
            ),
        )
        runs.append(snapshot)
        if job_id == "first" or damage != "intent":
            queue.complete(job_id, "worker", snapshot_run_id=snapshot.manifest.run_id)
        if job_id == "first":
            old_pointer = store.latest_path.read_bytes()
    if damage == "job":
        with queue.database.transaction() as connection:
            connection.execute("UPDATE jobs SET trigger='nightly' WHERE job_id='second'")
    queue.database.close()
    pointer = store.latest_path.read_bytes()
    store.latest_path.write_bytes(b"{")
    if damage == "manifest":
        snapshot.path.write_bytes(snapshot.path.read_bytes().replace(b"test.json", b"next.json"))
    elif damage == "artifact":
        store.artifacts.path_for(item.ref.artifact_id).unlink()
    elif damage == "superseded":
        (tmp_path / ".latest-receipt.json").write_bytes(old_pointer)
    elif damage == "receipt":
        (tmp_path / ".latest-receipt.json").unlink(missing_ok=True)
    elif damage == "wal":
        (tmp_path / "trading_max.db-wal").write_bytes(b"nonempty")
    sidecars = {p: p.read_bytes() for p in tmp_path.glob("trading_max.db-*")}
    before = {p: p.read_bytes() for p in store.snapshots_root.rglob("*") if p.is_file()}
    result = main(["repair-latest", "--state-root", str(tmp_path)])
    assert {p: p.read_bytes() for p in tmp_path.glob("trading_max.db-*")} == sidecars
    assert {p: p.read_bytes() for p in store.snapshots_root.rglob("*") if p.is_file()} == before
    if damage == "pointer":
        assert result == 0
        assert store.latest_path.read_bytes() == pointer
        assert store.latest() == runs[1]
        assert store.load(runs[0].manifest.run_id) == runs[0]
    else:
        assert result == 1
        assert store.latest_path.read_bytes() == b"{"


def test_publish_syncs_root_after_receipt_rename(tmp_path, monkeypatch):
    store = SnapshotStore(tmp_path)
    synced = []
    monkeypatch.setattr(
        "trading_max.infrastructure.snapshots.sync_directory",
        lambda path: synced.append((path, store.receipt_path.exists())),
        raising=False,
    )
    artifact = store.artifacts.put_json(key="account/test.json", payload={"ok": True})
    store.publish(scope="accounts", source="test", artifacts=[artifact])
    assert synced == [(store.root, True)]
