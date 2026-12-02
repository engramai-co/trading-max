from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max.backup_repository import BackupRepository, exclusive_lock
from trading_max.infrastructure import SnapshotStore
from trading_max.service_retention import (
    ServiceRetention,
    inventory,
    retain_immutable_coverage,
    retained_dates,
)


def test_nightly_reachability_scan_is_reused_only_under_uninterrupted_locks(tmp_path, monkeypatch):
    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    original = maintenance._eligible
    calls = []

    def eligible(context):
        with (
            pytest.raises(RuntimeError, match="holds the lock"),
            exclusive_lock(service / ".deployment.lock"),
        ):
            pass
        with (
            pytest.raises(RuntimeError, match="holds the lock"),
            exclusive_lock(maintenance.repository.lock),
        ):
            pass
        calls.append(True)
        return original(context)

    monkeypatch.setattr(maintenance, "_eligible", eligible)
    maintenance.maintain_repository(backup["id"])
    assert len(calls) == 1
    plan = maintenance.plan()
    maintenance.apply(plan, verified_backup_id=backup["id"])
    assert len(calls) == 3  # A saved/external plan must always recheck reachability.


def host(root: Path):
    now = datetime.now(UTC)
    service = root / "service"
    (service / "releases").mkdir(parents=True)
    (service / "backups").mkdir()
    (service / "deployments").mkdir()
    releases = []
    for i in range(6):
        name = str(i) * 12 + "-aaaaaaaa"
        release = service / "releases" / name
        release.mkdir()
        (release / "runtime").write_text("synthetic runtime " * 8)
        subprocess.run(  # noqa: S603 - synthetic temporary repositories
            ["/usr/bin/git", "init", "-q", str(release)], check=True
        )
        subprocess.run(  # noqa: S603 - synthetic temporary repositories
            ["/usr/bin/git", "-C", str(release), "add", "runtime"], check=True
        )
        subprocess.run(  # noqa: S603 - synthetic temporary repositories
            [
                "/usr/bin/git",
                "-C",
                str(release),
                "-c",
                "user.name=Synthetic",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        os.utime(release, (now.timestamp() - 172800,) * 2)
        releases.append(release)
        record = {
            "candidate": str(release),
            "previous": str(releases[max(i - 1, 0)]),
            "phase": "healthy",
            "state": str(root / "state"),
        }
        (service / "deployments" / (name + ".json")).write_text(json.dumps(record))
    (service / "app").symlink_to(releases[-1])
    state = root / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as db:
        db.execute("CREATE TABLE example(value TEXT)")
    store = SnapshotStore(state)
    item = store.artifacts.put_json(key="fixture.json", payload={"ok": True})
    store.publish(scope="accounts", source="synthetic", artifacts=[item])
    backup = BackupRepository(service / "backups/repository").create(state, now=now)
    return service, releases, backup


def test_cleanup_is_bounded_and_preserves_current_rollback_and_unknown_paths(tmp_path):
    service, releases, backup = host(tmp_path)
    unknown = service / "releases/user-work"
    unknown.mkdir()
    (unknown / "important").write_text("keep")
    maintenance = ServiceRetention(service)
    plan = maintenance.plan()
    assert len(plan["items"]) == 3
    assert set(plan["protected"]) == {str(p) for p in releases[-3:]}
    result = maintenance.apply(plan, verified_backup_id=backup["id"], max_items=1)
    assert result["removedItems"] == 1
    assert all(p.exists() for p in releases[-3:])
    assert unknown.exists()
    assert (tmp_path / "state/latest.json").exists()
    journal = json.loads(Path(result["journal"]).read_text())
    assert journal["items"][0]["status"] == "removed"
    assert not Path(journal["items"][0]["quarantine"]).exists()


@pytest.mark.parametrize("dependency", [False, True])
def test_one_cleanup_batch_can_retire_multiple_shared_runtime_aliases(tmp_path, dependency):
    service, releases, backup = host(tmp_path)
    content = b"synthetic immutable Node executable"
    pool = service / "toolchains/node-blobs" / hashlib.sha256(content).hexdigest()
    pool.parent.mkdir(parents=True)
    pool.write_bytes(content)
    pool.chmod(0o444 if dependency else 0o555)
    for release in releases:
        (release / ".node-runtime").mkdir()
        os.link(pool, release / ".node-runtime/node")
        (release / ".git/info/exclude").write_text(".node-runtime/\n")
        os.utime(release, (0, 0))
    maintenance = ServiceRetention(service)
    result = maintenance.apply(maintenance.plan(), verified_backup_id=backup["id"], max_items=2)
    assert result["removedItems"] == 2
    assert all(not release.exists() for release in releases[:2])
    assert all((release / ".node-runtime/node").read_bytes() == content for release in releases[2:])
    assert pool.read_bytes() == content


def test_cleanup_fingerprint_is_stable_when_device_changes(tmp_path, monkeypatch):
    path = tmp_path / "artifact"
    path.write_text("synthetic")
    current = inventory(path)
    lstat = Path.lstat

    def remounted(target):
        original = lstat(target)
        if target != path:
            return original
        metadata = {
            name: getattr(original, name) for name in dir(original) if name.startswith("st_")
        }
        metadata["st_dev"] += 1
        return SimpleNamespace(**metadata)

    monkeypatch.setattr(Path, "lstat", remounted)
    remounted = inventory(path)
    assert remounted["portableFingerprint"] == current["portableFingerprint"]
    assert remounted["fingerprint"] != current["fingerprint"]


def test_shared_runtime_content_changes_are_detected_even_with_restored_mtime(tmp_path):
    runtime = tmp_path / "release/.node-runtime"
    runtime.mkdir(parents=True)
    node = runtime / "node"
    node.write_bytes(b"original")
    node.chmod(0o555)
    os.link(node, tmp_path / "pool")
    before = inventory(runtime.parent)
    stamp = node.stat()
    node.chmod(0o755)
    node.write_bytes(b"modified")
    node.chmod(0o555)
    os.utime(node, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert node.stat().st_size == stamp.st_size
    assert inventory(runtime.parent)["fingerprint"] != before["fingerprint"]


@pytest.mark.parametrize("change", ["deployment", "target", "corrupt-backup", "wrong-state"])
def test_changed_or_unrecoverable_inputs_stop_before_deletion(tmp_path, change):
    service, releases, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    plan = maintenance.plan()
    if change == "deployment":
        (service / "app").unlink()
        (service / "app").symlink_to(releases[-2])
    elif change == "target":
        (releases[0] / "runtime").write_text("user changes")
    elif change == "wrong-state":
        manifest = json.loads(Path(backup["manifest"]).read_text())
        manifest["sourceState"] = str(tmp_path / "other-state")
        Path(backup["manifest"]).write_text(json.dumps(manifest))
    else:
        repo = maintenance.repository
        manifest = json.loads(Path(backup["manifest"]).read_text())
        repo.blob_path(manifest["files"]["trading_max.db"]["sha256"]).write_bytes(
            gzip.compress(b"bad")
        )
    with pytest.raises(ValueError):
        maintenance.apply(plan, verified_backup_id=backup["id"])
    assert all(p.exists() for p in releases)


def test_deployment_lock_and_interrupted_recovery_are_protected(tmp_path):
    service, releases, backup = host(tmp_path)
    record = service / "deployments" / (releases[1].name + ".json")
    data = json.loads(record.read_text())
    data["phase"] = "rollback-failed"
    record.write_text(json.dumps(data))
    maintenance = ServiceRetention(service)
    with exclusive_lock(service / ".deployment.lock"), pytest.raises(RuntimeError, match="lock"):
        maintenance.plan()
    plan = maintenance.plan()
    assert str(releases[0]) in plan["protected"]
    assert str(releases[1]) in plan["protected"]
    assert len(plan["items"]) == 1
    assert (
        maintenance.apply(plan, verified_backup_id=backup["id"], max_bytes=1)["removedItems"] == 0
    )


def test_date_buckets_do_not_keep_every_deployment_on_the_same_day():
    start = datetime(2026, 9, 1, tzinfo=UTC)
    items = [(str(i), start + timedelta(minutes=i)) for i in range(50)]
    assert retained_dates(items) == {"47", "48", "49"}


def test_interrupted_checkpoint_retirement_protects_its_recovery_point(tmp_path):
    from trading_max.checkpoint_migration import RECEIPT_FORMAT

    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    base = maintenance.repository.read_manifest(backup["id"])
    start = datetime.now(UTC) - timedelta(days=3)
    for i in range(5):
        stamp = start + timedelta(minutes=i)
        backup_id = stamp.strftime("%Y%m%dT%H%M%SZ-") + str(i) * 12
        manifest = {**base, "id": backup_id, "createdAt": stamp.isoformat()}
        manifest["importedCheckpointSha256"] = "a" * 64
        path = maintenance.repository.manifest_path(backup_id)
        path.write_text(json.dumps(manifest))
        os.utime(path, (start.timestamp(),) * 2)
        if i == 0:
            oldest = backup_id
    receipt = service / "backups/emergency-checkpoints/synthetic/retirement.json"
    receipt.parent.mkdir(parents=True)
    payload = {
        "format": RECEIPT_FORMAT,
        "phase": "retiring",
        "backupId": oldest,
        "sourceManifestSha256": "a" * 64,
    }
    receipt.write_text(json.dumps(payload))
    assert not any(oldest in item["path"] for item in maintenance.plan()["items"])
    payload["phase"] = "retired"
    receipt.write_text(json.dumps(payload))
    assert any(oldest in item["path"] for item in maintenance.plan()["items"])


def test_date_rotation_cannot_remove_last_copy_of_published_or_imported_history():
    def point(hour, entries):
        return {
            "createdAt": f"2026-01-01T{hour:02d}:00:00+00:00",
            "files": {name: {"sha256": digest} for name, digest in entries},
        }

    older = [
        ("artifacts/sha256/old", "a"),
        ("snapshots/old/manifest.json", "b"),
        ("trading212/invest/snapshots/old.json", "e"),
        ("raw/fund-holdings/fund.json", "f"),
        ("legacy-archive-compat/old/recovery.json", "g"),
    ]
    current = [("artifacts/sha256/current", "c")]
    manifests = {
        "old": point(1, older),
        "old-superset": point(2, [*older, ("imports/source.csv", "d")]),
        "recent": point(3, current),
        "latest": point(4, current),
    }
    retained = retain_immutable_coverage(manifests, {"latest"})
    assert retained == {"latest", "old-superset"}
    original = {(n, e["sha256"]) for m in manifests.values() for n, e in m["files"].items()}
    recovered = {(n, e["sha256"]) for name in retained for n, e in manifests[name]["files"].items()}
    assert recovered == original


@pytest.mark.parametrize(
    "source_path",
    [
        "trading212/invest/exports/source.csv",
        "raw/fund-holdings/fund.json",
        "legacy-archive-compat/old/excluded-members.tar.gz",
    ],
)
def test_legacy_source_without_modern_artifact_copy_is_preserved(source_path):
    manifests = {
        "old": {
            "createdAt": "2026-01-01T00:00:00+00:00",
            "files": {source_path: {"sha256": "original"}},
        },
        "latest": {"createdAt": "2026-01-02T00:00:00+00:00", "files": {}},
    }
    assert retain_immutable_coverage(manifests, {"latest"}) == {"old", "latest"}


def test_changed_bytes_at_equal_immutable_path_are_conservatively_retained():
    manifests = {
        str(i): {
            "createdAt": f"2026-01-01T0{i}:00:00+00:00",
            "files": {"artifacts/sha256/same": {"sha256": str(i)}},
        }
        for i in (1, 2)
    }
    assert retain_immutable_coverage(manifests, {"2"}) == {"1", "2"}


def test_referenced_backup_blobs_are_never_cleanup_candidates(tmp_path):
    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    blob = maintenance.repository.blob_path("f" * 64)
    blob.parent.mkdir(exist_ok=True)
    blob.write_bytes(gzip.compress(b"unpublished"))
    os.utime(blob, (datetime.now(UTC).timestamp() - 172800,) * 2)
    plan = maintenance.plan()
    blobs = [item for item in plan["items"] if item["kind"] == "backup-blob"]
    assert [item["path"] for item in blobs] == [str(blob.relative_to(service))]
    assert not any(item["path"].endswith(backup["id"] + ".json") for item in plan["items"])


def test_nightly_maintenance_retires_only_old_unprotected_runtimes_and_orphans(tmp_path):
    service, releases, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    blob = maintenance.repository.blob_path("f" * 64)
    blob.parent.mkdir(exist_ok=True)
    blob.write_bytes(gzip.compress(b"unpublished"))
    os.utime(blob, (datetime.now(UTC).timestamp() - 172800,) * 2)
    result = maintenance.maintain_repository(backup["id"])
    assert result["removedItems"] == 4
    assert not blob.exists()
    assert not any(path.exists() for path in releases[:3])
    assert all(path.exists() for path in releases[3:])
    assert maintenance.repository.verify(backup["id"])["snapshotRunId"]


def test_interrupted_quarantine_stops_subsequent_cleanup(tmp_path):
    service, releases, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    plan = maintenance.plan()
    journal = service / "maintenance/unfinished/journal.json"
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({"items": [{"status": "detached"}]}))
    with pytest.raises(ValueError, match="unfinished cleanup"):
        maintenance.apply(plan, verified_backup_id=backup["id"])
    assert all(path.exists() for path in releases)


def test_nightly_keeps_linked_node_and_retires_only_old_unreferenced_verified_binary(tmp_path):
    service, releases, backup = host(tmp_path)
    pool = service / "toolchains/node-blobs"
    pool.mkdir(parents=True)
    paths = []
    for data in [b"linked runtime", b"unreferenced runtime", b"recent runtime"]:
        path = pool / hashlib.sha256(data).hexdigest()
        path.write_bytes(data)
        os.utime(path, (datetime.now(UTC).timestamp() - 172800,) * 2)
        paths.append(path)
    os.link(paths[0], releases[-1] / "node")
    os.utime(paths[2], None)
    unknown = pool / "user-work"
    unknown.write_text("keep")
    maintenance = ServiceRetention(service)
    plan = maintenance.plan()
    toolchains = [p for p in plan["items"] if p["kind"] == "toolchain"]
    assert [p["path"] for p in toolchains] == [str(paths[1].relative_to(service))]
    maintenance.maintain_repository(backup["id"])
    assert paths[0].exists() and paths[2].exists() and unknown.exists()
    assert not paths[1].exists()


def test_nightly_reclaims_only_unlinked_old_dependency_blob(tmp_path):
    service, releases, backup = host(tmp_path)
    from trading_max.shared_runtime import share_dependencies

    release = releases[-1]
    dependency = release / ".venv/lib/python3.12/site-packages/pkg/data"
    dependency.parent.mkdir(parents=True)
    dependency.write_bytes(b"synthetic dependency " * 1000)
    pool = service / "toolchains/package-blobs"
    share_dependencies(release, pool)
    blob = next(pool.iterdir())
    os.utime(blob, (0, 0))
    maintenance = ServiceRetention(service)
    assert not any(p["kind"] == "runtime-dependency" for p in maintenance.plan()["items"])
    dependency.unlink()
    assert any(p["kind"] == "runtime-dependency" for p in maintenance.plan()["items"])
    maintenance.maintain_repository(backup["id"])
    assert not blob.exists()


def orphan_blobs(maintenance, count):
    paths = []
    for i in range(count):
        content = f"synthetic orphan {i}".encode()
        path = maintenance.repository.blob_path(hashlib.sha256(content).hexdigest())
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(gzip.compress(content))
        os.utime(path, (0, 0))
        paths.append(path)
    return paths


def orphan_plan(maintenance):
    plan = maintenance.plan()
    plan["items"] = [item for item in plan["items"] if item["kind"] == "backup-blob"]
    return plan


def test_nightly_small_file_backlog_is_not_limited_to_64_candidates(tmp_path):
    service, releases, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    paths = orphan_blobs(maintenance, 130)
    result = maintenance.maintain_repository(backup["id"])
    assert result["removedItems"] == 133
    assert result["remainingItems"] == 0
    assert not any(path.exists() for path in paths)
    assert all(path.exists() for path in releases[-3:])


def test_many_small_orphans_use_bounded_journals_and_preserve_referenced_files(
    tmp_path, monkeypatch
):
    import trading_max.service_retention as module

    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    paths = orphan_blobs(maintenance, 130)
    writes = []
    write = module.atomic_json

    def recording_write(path, value):
        if path.name == "journal.json":
            writes.append(len(value["items"]))
        return write(path, value)

    monkeypatch.setattr(module, "atomic_json", recording_write)
    result = maintenance.apply(
        orphan_plan(maintenance), verified_backup_id=backup["id"], max_items=200
    )
    assert result["removedItems"] == 130
    assert result["remainingItems"] == 0
    assert result["limitReason"] is None
    assert len(result["journals"]) == 3
    assert writes == [64, 64, 64, 64, 64, 64, 2, 2, 2]
    assert not any(path.exists() for path in paths)
    assert maintenance.repository.verify(backup["id"])["snapshotRunId"]


def test_time_budget_stops_at_a_completed_batch_and_next_run_can_continue(tmp_path, monkeypatch):
    import trading_max.service_retention as module

    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    paths = orphan_blobs(maintenance, 130)
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    remove = maintenance._remove_batch

    def timed_remove(*args):
        result = remove(*args)
        clock[0] += 61
        return result

    monkeypatch.setattr(maintenance, "_remove_batch", timed_remove)
    result = maintenance.apply(
        orphan_plan(maintenance), verified_backup_id=backup["id"], max_items=200
    )
    assert result["removedItems"] == 64
    assert result["remainingItems"] == 66
    assert result["limitReason"] == "time-budget"
    assert sum(path.exists() for path in paths) == 66
    monkeypatch.setattr(maintenance, "_remove_batch", remove)
    resumed = maintenance.apply(
        orphan_plan(maintenance), verified_backup_id=backup["id"], max_items=200
    )
    assert resumed["removedItems"] == 66


def test_deployment_request_yields_between_completed_batches(tmp_path, monkeypatch):
    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    paths = orphan_blobs(maintenance, 130)
    marker = service / ".deployment-request-test.json"
    remove = maintenance._remove_batch

    def request_deploy(*args):
        result = remove(*args)
        marker.write_text(json.dumps({"pid": os.getpid()}))
        return result

    monkeypatch.setattr(maintenance, "_remove_batch", request_deploy)
    with pytest.raises(InterruptedError, match="yielded"):
        maintenance.apply(orphan_plan(maintenance), verified_backup_id=backup["id"], max_items=200)
    assert sum(path.exists() for path in paths) == 66
    marker.unlink()
    monkeypatch.setattr(maintenance, "_remove_batch", remove)
    result = maintenance.apply(
        orphan_plan(maintenance), verified_backup_id=backup["id"], max_items=200
    )
    assert result["removedItems"] == 66


@pytest.mark.parametrize("stage", ["rename", "unlink"])
def test_interrupted_small_file_batch_preserves_journal_and_blocks_more_cleanup(
    tmp_path, monkeypatch, stage
):
    service, releases, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    paths = orphan_blobs(maintenance, 70)
    plan = orphan_plan(maintenance)
    original = getattr(Path, stage)
    calls = 0

    def interrupt(path, *args, **kwargs):
        nonlocal calls
        managed = (
            path in paths if stage == "rename" else path.parent.parent == service / "maintenance"
        )
        if managed:
            calls += 1
            if calls == 2:
                raise OSError("synthetic interruption")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, stage, interrupt)
    with pytest.raises(OSError, match="synthetic interruption"):
        maintenance.apply(plan, verified_backup_id=backup["id"], max_items=100)
    monkeypatch.setattr(Path, stage, original)
    journal_path = next((service / "maintenance").glob("*/journal.json"))
    journal = json.loads(journal_path.read_text())
    assert len(journal["items"]) == 64
    assert {item["status"] for item in journal["items"]} == {
        "pending" if stage == "rename" else "detached"
    }
    assert all(path.exists() for path in releases)
    with pytest.raises(ValueError, match="unfinished cleanup"):
        maintenance.apply(orphan_plan(maintenance), verified_backup_id=backup["id"], max_items=100)


def test_small_file_batch_still_honors_item_byte_and_age_limits(tmp_path):
    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    paths = orphan_blobs(maintenance, 130)
    os.utime(paths[0], None)
    plan = orphan_plan(maintenance)
    assert len(plan["items"]) == 129
    result = maintenance.apply(plan, verified_backup_id=backup["id"], max_items=80)
    assert result["removedItems"] == 80
    assert result["remainingItems"] == 49
    assert paths[0].exists()
    assert result["limitReason"] == "item-or-byte-budget"
    plan = orphan_plan(maintenance)
    result = maintenance.apply(plan, verified_backup_id=backup["id"], max_items=80, max_bytes=100)
    assert result["removedBytes"] <= 100
    assert result["removedItems"] < 49


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan")])
def test_cleanup_rejects_invalid_time_budget(tmp_path, seconds):
    service, _, backup = host(tmp_path)
    maintenance = ServiceRetention(service)
    with pytest.raises(ValueError, match="limits"):
        maintenance.apply({}, verified_backup_id=backup["id"], max_seconds=seconds)
