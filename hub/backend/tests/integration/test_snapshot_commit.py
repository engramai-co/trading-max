from pathlib import Path

import pytest
from trading_max.application import StageRegistry, StageResult
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.domain import JobStatus, StageStatus
from trading_max.infrastructure import (
    SnapshotStore,
    SqliteDatabase,
    SqliteJobQueue,
    durable_files,
    snapshots,
)
from trading_max.worker import DurableWorker


@pytest.mark.parametrize("fault", ["pointer_sync", "receipt_rename", "receipt_sync"])
def test_worker_rejects_visible_snapshot_after_publication_io_error(tmp_path, monkeypatch, fault):
    store = SnapshotStore(tmp_path)
    artifact = store.artifacts.put_json(key="fixture.json", payload={"value": 1})

    class Collect:
        name = "fixture.collect"
        version = "v1"
        dependencies = ()
        required_for = frozenset({"intraday"})

        def run(self, _context):
            return StageResult(artifacts=(artifact.ref,))

    queue = SqliteJobQueue(SqliteDatabase(tmp_path / "trading_max.db"))
    publish = TypedPublishSnapshotStage(store.artifacts, store)
    registry = StageRegistry([Collect(), publish])
    job = queue.enqueue(
        "live",
        trigger="live",
        stages=[(Collect.name, Collect.version), (publish.name, publish.version)],
    )
    replace = Path.replace
    sync = durable_files.sync_directory

    def fail_rename(path, dest):
        if dest == store.receipt_path:
            raise OSError("receipt rename failed")
        return replace(path, dest)

    def fail_sync(path, *, barrier=False):
        if path == store.root and store.latest_path.exists():
            raise OSError("directory sync failed")
        sync(path, barrier=barrier)

    if fault == "receipt_rename":
        monkeypatch.setattr(Path, "replace", fail_rename)
    else:
        module = durable_files if fault == "pointer_sync" else snapshots
        monkeypatch.setattr(module, "sync_directory", fail_sync)
    try:
        assert DurableWorker(queue, registry).run_once()
        assert store.latest().manifest.source == f"intraday:{job.job_id}"
        failed = queue.get(job.job_id)
        assert failed.status == JobStatus.FAILED
        assert failed.stages[-1].status == StageStatus.FAILED
        assert failed.error_code == "snapshot.commit_failed"
        assert failed.snapshot_run_id is None
    finally:
        queue.database.close()
