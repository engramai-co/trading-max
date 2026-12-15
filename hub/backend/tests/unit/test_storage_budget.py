import json
import os
import time
from datetime import UTC, datetime, timedelta

import pytest
from trading_max.storage_budget import bound_filing_cache, usage, write_budget_report


def test_complete_footprint_counts_nested_roots_once_and_does_not_follow_links(tmp_path):
    service = tmp_path / "service"
    release = service / "releases/one"
    release.mkdir(parents=True)
    artifact = release / "runtime"
    artifact.write_bytes(b"x" * 9000)
    (service / "app").symlink_to(release, target_is_directory=True)
    os.link(artifact, service / "second-name")
    (service / "unknown-extra-file").write_bytes(b"x" * 7)
    result = usage({"releases": service / "releases", "other": service})
    assert result["fileBytes"] == 9007
    assert result["files"] == 2
    assert result["categories"]["other"]["fileBytes"] == 7
    assert result["allocatedBytes"] >= result["fileBytes"]


def test_daily_capacity_history_is_bounded_and_predicts_growth_without_deleting_state(tmp_path):
    service = tmp_path / "service"
    state = tmp_path / "state"
    service.mkdir()
    state.mkdir()
    record = state / "financial-record"
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for day in range(100):
        record.write_bytes(b"x" * (day + 1) * 1000)
        report = write_budget_report(
            service,
            state,
            tmp_path / "logs",
            tmp_path / "legacy",
            budget=120000,
            now=start + timedelta(days=day),
        )
    assert report["dailyGrowthBytes"] > 0
    assert report["projectedDaysRemaining"] is not None
    assert (
        len(json.loads((service / "maintenance/storage-budget/history.json").read_text())["days"])
        == 90
    )
    assert record.stat().st_size == 100000
    assert report["status"] in {"warning", "critical", "over-budget"}


def test_daily_incremental_history_stays_compact_and_lossless(tmp_path):
    import sqlite3

    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as db:
        db.execute("CREATE TABLE observations(value INTEGER)")
    writer = ContentAddressedArtifactStore(
        state / "artifacts", history_mode="chunked", storage_mode="chunked"
    )
    snapshots = SnapshotStore(state, artifacts=writer)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    points = [
        {
            "bucket_at": (start + timedelta(minutes=10 * i)).isoformat(),
            "value": i / 7,
            "source_artifact_ids": ["synthetic-" + str(i)],
        }
        for i in range(1000)
    ]
    logical = 0
    saved = []
    for day in range(35):
        points.append(
            {"bucket_at": (start + timedelta(days=10 + day)).isoformat(), "value": day / 3}
        )
        item = writer.put_json(key="account/nav/valuation_history.json", payload={"points": points})
        snapshots.publish(scope="accounts", source="synthetic-daily", artifacts=[item])
        logical += writer.logical_size(item.ref.artifact_id)
        saved.append((item.ref.artifact_id, len(points)))
    reader = ContentAddressedArtifactStore(state / "artifacts")
    for artifact_id, count in (saved[0], saved[-1]):
        assert len(reader.get_json(artifact_id).payload["points"]) == count
    live = usage({"state": state})
    assert live["fileBytes"] < logical / 2


def test_cache_evicts_oldest_documents_first_and_leaves_pending_writes(tmp_path):
    cache = tmp_path / "research-cache/disclosures"
    cache.mkdir(parents=True)
    newest, oldest, middle = [cache / (key * 64 + ".html") for key in "abc"]
    for path, stamp in ((newest, 3), (oldest, 1), (middle, 2)):
        path.write_bytes(b"x" * 32_000)
        os.utime(path, (0, stamp))
    unknown = cache / "original-broker-record.json"
    unknown.write_text("keep")
    pending = cache / ".pending-synthetic"
    size = max(newest.stat().st_size, newest.stat().st_blocks * 512)
    deadline = time.monotonic() + 10
    with pending.open("wb") as stream:
        stream.write(b"partial")
        stream.flush()
        assert not bound_filing_cache(tmp_path, deadline=deadline, budget=3 * size)
        assert oldest.exists() and middle.exists() and newest.exists()
        assert bound_filing_cache(tmp_path, deadline=deadline, budget=size, max_files=1)
        assert not oldest.exists() and middle.exists() and newest.exists()
        assert not bound_filing_cache(tmp_path, deadline=deadline, budget=size)
        assert not middle.exists() and newest.exists()
        stream.write(b" complete")
    pending.replace(cache / ("d" * 64 + ".html"))
    assert (cache / ("d" * 64 + ".html")).read_bytes() == b"partial complete"
    assert unknown.read_text() == "keep"


def test_cache_rejects_links_and_bounds_traversal(tmp_path):
    deadline = time.monotonic() + 10
    cache = tmp_path / "research-cache/disclosures"
    assert not bound_filing_cache(tmp_path, deadline=deadline)
    assert not cache.exists()
    cache.mkdir(parents=True)
    target = tmp_path / ("b" * 64 + ".html")
    target.write_bytes(b"1" * 32_000)
    path = cache / ("a" * 64 + ".html")
    path.symlink_to(target)
    with pytest.raises(ValueError):
        bound_filing_cache(tmp_path, deadline=deadline, budget=1)
    assert path.is_symlink()
    path.unlink()
    path.write_bytes(b"2" * 32_000)
    with pytest.raises(TimeoutError):
        bound_filing_cache(tmp_path, deadline=0)
    assert path.exists()
    assert not bound_filing_cache(tmp_path, deadline=deadline, budget=1)
    assert not path.exists()
    cache.rmdir()
    cache.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        bound_filing_cache(tmp_path, deadline=deadline, budget=1)
    assert cache.is_symlink() and target.stat().st_size == 32_000


def test_cache_unlink_failure_is_logged_once_and_stays_over_budget(tmp_path, monkeypatch, caplog):
    cache = tmp_path / "research-cache/disclosures"
    cache.mkdir(parents=True)
    paths = [cache / (key * 64 + ".html") for key in "ab"]
    for path in paths:
        path.write_bytes(b"synthetic")

    def denied(name, *, dir_fd):
        assert name == paths[0].name
        raise PermissionError

    monkeypatch.setattr(os, "unlink", denied)
    assert bound_filing_cache(tmp_path, deadline=time.monotonic() + 10, budget=1)
    assert caplog.text.count("Filing cache eviction failed") == 1
    assert all(path.exists() for path in paths)
