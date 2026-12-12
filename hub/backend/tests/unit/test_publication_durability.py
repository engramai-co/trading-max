import os
import sys
from pathlib import Path

import pytest
from trading_max.infrastructure import SnapshotStore, durable_files
from trading_max.infrastructure.sqlite import SqliteDatabase


@pytest.mark.parametrize(
    "target", [".published", ".pending-publication", "manifest.json", "latest.json"]
)
@pytest.mark.parametrize("after", [False, True])
def test_interrupted_publication_reopens_complete_version(tmp_path, monkeypatch, target, after):
    store = SnapshotStore(tmp_path)
    old = store.artifacts.put_json(key="account/snapshot.json", payload={"value": "old"})
    store.publish(scope="accounts", source="test", artifacts=[old])
    new = store.artifacts.put_json(key="account/snapshot.json", payload={"value": "new"})
    replace = Path.replace

    def interrupt(path, dest):
        if dest.name != target:
            return replace(path, dest)
        if after:
            replace(path, dest)
        raise OSError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="publication interrupted"):
            store.publish(scope="accounts", source="test", artifacts=[new])
    reopened = SnapshotStore(tmp_path)
    latest = reopened.latest(verify_artifacts=True)
    ref = latest.manifest.artifacts[0]
    expected = "new" if after and target == "latest.json" else "old"
    assert reopened.artifacts.get_json(ref.artifact_id).payload == {"value": expected}


def test_directory_chain_and_commit_barrier(tmp_path, monkeypatch):
    calls = []

    def record(path, *, barrier=False):
        calls.append((path, barrier))

    monkeypatch.setattr(durable_files, "sync_directory", record)
    child = tmp_path / "parent" / "child"
    durable_files.commit_bytes(child / "receipt", b"ok")
    assert calls == [(child, False), (child.parent, False), (tmp_path, False), (child, True)]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS storage barrier")
def test_failed_device_barrier_is_not_acknowledged(tmp_path, monkeypatch):
    import fcntl

    def fail(fd, cmd):
        assert cmd == fcntl.F_FULLFSYNC
        assert os.path.samestat(os.fstat(fd), tmp_path.stat())
        raise OSError("flush failed")

    monkeypatch.setattr(fcntl, "fcntl", fail)
    with pytest.raises(OSError, match="flush failed"):
        durable_files.commit_bytes(tmp_path / "receipt", b"valid")
    assert (tmp_path / "receipt").read_bytes() == b"valid"


def test_durable_sqlite_write_restores_normal_mode_after_rollback(tmp_path):
    db = SqliteDatabase(tmp_path / "state.sqlite")
    try:

        def settings():
            return tuple(
                db.connection.execute(f"PRAGMA {key}").fetchone()[0]
                for key in ("synchronous", "fullfsync")
            )

        initial = settings()
        with pytest.raises(RuntimeError, match="interrupted"), db.durable_write():
            assert settings() == (2, 1)
            raise RuntimeError("interrupted")
        assert settings() == initial
        with db.durable_write():
            assert settings() == (2, 1)
        assert settings() == initial
    finally:
        db.close()
