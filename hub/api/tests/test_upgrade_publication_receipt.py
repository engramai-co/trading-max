import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest
from trading_max.domain import StageStatus
from trading_max.infrastructure import SnapshotStore, SqliteDatabase, SqliteJobQueue

ROOT = Path(__file__).resolve().parents[3]


def backup(tmp_path, kind="online"):
    script = (ROOT / "deploy/local/upgrade.sh").read_text()
    for anchor, name in (
        ("_write_fingerprint_lib() {", "tm_fp_lib.py"),
        ("backup_state_root() {", "backup.py"),
    ):
        code = script.split(anchor, 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        (tmp_path / name).write_text(code)
    return subprocess.run(
        [
            sys.executable,
            tmp_path / "backup.py",
            ROOT,
            tmp_path / "state",
            tmp_path / "backups",
            "1",
            kind,
            "60",
            "",
            tmp_path / "result",
            tmp_path,
            kind,
            "fixture",
        ],
        input="ready\n",
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.fixture
def publication(tmp_path):
    store = SnapshotStore(tmp_path / "state")
    queue = SqliteJobQueue(SqliteDatabase(store.root / "trading_max.db"))
    item = store.artifacts.put_json(key="test.json", payload={"value": 1})
    queue.enqueue("accounts", job_id="job", stages=[("snapshot.publish", "snapshot-v2")])
    assert queue.claim("worker", lease_seconds=60)
    try:
        yield store, queue, item
    finally:
        queue.database.close()


@pytest.mark.parametrize(
    ("fault", "legacy"),
    [("latest.json", False), (".latest-receipt.json", False), (".latest-receipt.json", True)],
)
def test_retry_backup_after_enospc(tmp_path, monkeypatch, publication, fault, legacy):
    store, queue, item = publication
    if legacy:
        store.publish(scope="accounts", source="previous", artifacts=[item])
        old_pointer = store.latest_path.read_bytes()
    replace = Path.replace

    def interrupt(path, dest):
        if dest.name == fault:
            raise OSError(errno.ENOSPC, "disk full")
        return replace(path, dest)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="disk full"):
            store.publish(
                scope="accounts",
                source="on_demand:job",
                artifacts=[item],
                prepare=lambda run: queue.prepare_publication("job", "worker", run),
            )
    run = queue.get("job").snapshot_run_id
    if legacy:
        queue.complete("job", "worker", snapshot_run_id=run)
    else:
        error = {"error_code": "snapshot.commit_failed", "error_message": "disk full"}
        queue.set_stage("job", "worker", "snapshot.publish", StageStatus.FAILED, **error)
        queue.fail("job", "worker", **error)
    finished = queue.get("job")
    if fault == "latest.json":
        assert backup(tmp_path).returncode == 0
        assert not store.receipt_path.exists()
        assert not store.was_published(run)
        assert store.latest() is None
        return

    pending = store.latest().path.with_name(".pending-publication")
    pointer = store.latest_path.read_bytes()
    assert pending.read_bytes() == pointer
    if legacy:
        assert store.receipt_path.read_bytes() == old_pointer != pointer
    else:
        assert not store.receipt_path.exists()
    result = backup(tmp_path)
    assert queue.get("job") == finished
    assert result.returncode == 0, result.stderr
    assert not pending.exists()
    assert store.receipt_path.read_bytes() == pointer
    assert store.latest_path.read_bytes() == pointer
    result = backup(tmp_path, "upgrade")
    assert result.returncode == 0, result.stderr
    for kind in ("online", "upgrade"):
        copy = SnapshotStore(tmp_path / "backups" / kind)
        assert copy.receipt_path.read_bytes() == pointer
        assert copy.latest().manifest.run_id == run


@pytest.mark.parametrize("damage", ["pending", "intent", "stage", "source", "manifest", "artifact"])
def test_backup_rejects_unconfirmed_receipt(tmp_path, publication, damage):
    store, queue, item = publication
    snapshot = store.publish(
        scope="accounts",
        source="nightly:job" if damage == "source" else "on_demand:job",
        artifacts=[item],
        prepare=lambda run: queue.prepare_publication("job", "worker", run),
    )
    if damage == "stage":
        queue.fail("job", "worker", error_code="snapshot.commit_failed", error_message="disk full")
    elif damage != "intent":
        queue.complete("job", "worker", snapshot_run_id=snapshot.manifest.run_id)
    pending = store.receipt_path.replace(snapshot.path.with_name(".pending-publication"))
    if damage == "pending":
        pending.write_text("{}")
    if damage == "manifest":
        pointer = json.loads(store.latest_path.read_bytes())
        pointer["manifest_sha256"] = "0" * 64
        pending.write_text(json.dumps(pointer))
        store.latest_path.write_bytes(pending.read_bytes())
    if damage == "artifact":
        store.artifacts.path_for(item.ref.artifact_id).unlink()
    assert backup(tmp_path).returncode != 0
    assert pending.exists()
    assert not store.receipt_path.exists()
    assert not (tmp_path / "backups" / "online").exists()
