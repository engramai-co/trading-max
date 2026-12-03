from __future__ import annotations

import errno
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from trading_max import physical_recovery as physical
from trading_max import recovery_checkpoint as checkpoints
from trading_max.background_backup import backup_stalled, pending, run_background
from trading_max.backup_repository import BackupRepository, exclusive_lock
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
from trading_max.pack_maintenance import pack_state


def example(root, *, packed=False, extra=0):
    root.mkdir()
    with sqlite3.connect(root / "trading_max.db") as db:
        db.execute("CREATE TABLE values_table(value INTEGER)")
        db.execute("INSERT INTO values_table VALUES (17)")
    (root / "secrets").mkdir()
    (root / "secrets/key").write_text("synthetic-excluded")
    store = ContentAddressedArtifactStore(root / "artifacts", storage_mode="chunked")
    item = store.put_json(
        key="test.json", payload={"rows": [{"n": n, "text": "synthetic" * 32} for n in range(1000)]}
    )
    small = store.put_json(key="small.json", payload={"value": 3})
    binary = store.put_bytes(key="source.csv", content=b"synthetic,data\n1,2\n")
    snap = SnapshotStore(root, artifacts=store).publish(
        scope="accounts", source="synthetic", artifacts=[item, small, binary]
    )
    for n in range(extra):
        (root / f"fixture-{n}.txt").write_text(f"synthetic-{n}")
    if packed:
        pack_state(root, root.parent / "pack-journals")
    return snap.manifest.run_id, item.ref.artifact_id


@pytest.mark.parametrize("packed", [False, True])
def test_physical_recovery_survives_source_loss_and_preserves_bytes(tmp_path, packed):
    state = tmp_path / "state"
    run_id, artifact_id = example(state, packed=packed)
    raw = SnapshotStore(state).artifacts.content_bytes(artifact_id)
    repo = BackupRepository(tmp_path / "repository")
    result = repo.create(state, artifact_encoding="sealed")
    manifest = repo.read_manifest(result["id"])
    assert manifest["artifactEncoding"] == "sealed"
    assert result["snapshotRunId"] == run_id
    assert result["archiveStatus"] == "verified"
    assert not any("secrets" in name for name in manifest["files"])
    assert not pending(repo)
    second = repo.create(state, artifact_encoding="sealed")
    assert second["writtenBytes"] == 0
    assert second["reusedFiles"] == second["files"]
    shutil.rmtree(state)
    restored = tmp_path / "restored"
    repo.restore(result["id"], restored)
    assert SnapshotStore(restored).artifacts.content_bytes(artifact_id) == raw
    assert SnapshotStore(restored).latest().manifest.run_id == run_id
    with sqlite3.connect(restored / "trading_max.db") as db:
        assert db.execute("SELECT * FROM values_table").fetchall() == [(17,)]
    assert not (restored / "secrets").exists()
    assert all(
        (restored / name).stat().st_ino != physical.raw_path(repo, item["sha256"]).stat().st_ino
        for name, item in manifest["files"].items()
    )
    with pytest.raises(FileExistsError):
        repo.restore(result["id"], restored)


@pytest.mark.parametrize("representation", ["gzip", "pack"])
def test_sealed_recovery_reads_compressed_pool_without_recreating_raw_files(
    tmp_path, representation
):
    state = tmp_path / "state"
    run_id, artifact_id = example(state, packed=True)
    expected = SnapshotStore(state).artifacts.content_bytes(artifact_id)
    repo = BackupRepository(tmp_path / "repository")
    backup = repo.create(state, artifact_encoding="sealed")
    originals = list((repo.root / "physical").glob("*/*"))
    for path in originals:
        raw = path.read_bytes()
        if representation == "gzip":
            target = repo.blob_path(path.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(gzip.compress(raw, mtime=0))
        else:
            repo.packs.add({"blob/" + path.name: raw})
        path.unlink()
    if representation == "pack":
        repo.packs.close()
        repo.packs.index.unlink()
        repo.packs.rebuild()
    (repo.root / physical.COMPRESSION_POLICY).write_text(
        json.dumps({"schemaVersion": 1, "enabled": True})
    )
    assert repo.verify(backup["id"])["snapshotRunId"] == run_id
    again = repo.create(state, artifact_encoding="sealed")
    assert again["writtenBytes"] == 0
    assert not list((repo.root / "physical").glob("*/*"))
    shutil.rmtree(state)
    repo.restore(backup["id"], tmp_path / "restored")
    restored = SnapshotStore(tmp_path / "restored")
    assert restored.latest().manifest.run_id == run_id
    assert restored.artifacts.content_bytes(artifact_id) == expected


@pytest.mark.parametrize("problem", ["digest", "size", "raw-corrupt"])
def test_compressed_recovery_fails_closed(tmp_path, problem):
    repo = BackupRepository(tmp_path / "repository")
    raw = b"synthetic bytes"
    digest = hashlib.sha256(raw).hexdigest()
    path = repo.blob_path(digest)
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress(raw if problem != "digest" else b"corrupt content"))
    if problem == "raw-corrupt":
        alias = physical.raw_path(repo, digest)
        alias.parent.mkdir(parents=True)
        alias.write_bytes(b"corrupt bytes!")
    files = {"synthetic.txt": {"sha256": digest, "size": 1 if problem == "size" else len(raw)}}
    with pytest.raises(ValueError, match=r"size|checksum"):
        physical.verify_objects(repo, files, tmp_path / "restored")


def test_sealed_verification_reads_each_pack_once_with_a_small_cache(tmp_path, monkeypatch):
    from trading_max.infrastructure import object_packs

    repo = BackupRepository(tmp_path / "repository")
    repo.packs.cache_bytes = 48 * 1024  # One decoded block, not the entire recovery.
    payloads = {}
    for group in range(4):
        records = {}
        for number in range(4):
            name = f"{number}-{group}.bin"
            raw = (f"synthetic-{group}-{number}".encode() * 1024)[:8192]
            digest = hashlib.sha256(raw).hexdigest()
            records["blob/" + digest] = raw
            payloads[name] = raw
        repo.packs.add(records)
    files = {
        name: {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "mode": 0o400}
        for name, raw in sorted(payloads.items())  # Interleave records from all blocks.
    }
    repo.packs.close()
    decoded = []
    original = object_packs.decode

    def counted(content):
        decoded.append(hashlib.sha256(content).hexdigest())
        return original(content)

    monkeypatch.setattr(object_packs, "decode", counted)
    destination = tmp_path / "restored"
    with repo.packs.scan_reads(max_bytes=1):
        physical.verify_objects(repo, files, destination)
    assert len(decoded) == len(set(decoded)) == 4
    for name, raw in payloads.items():
        assert (destination / name).read_bytes() == raw
        assert (destination / name).stat().st_mode & 0o777 == 0o400


def test_sealed_verification_preserves_raw_precedence(tmp_path, monkeypatch):
    repo = BackupRepository(tmp_path / "repository")
    raw = b"synthetic original"
    digest = hashlib.sha256(raw).hexdigest()
    source = physical.raw_path(repo, digest)
    source.parent.mkdir(parents=True)
    source.write_bytes(raw)

    def unrelated_index(_):
        raise AssertionError("a raw recovery must not depend on an unrelated pack index")

    monkeypatch.setattr(repo.packs, "location", unrelated_index)
    physical.verify_objects(repo, {"original.txt": {"sha256": digest, "size": len(raw)}})


def test_sealed_reader_probe_covers_reuse_restore_and_index_rebuild():
    from trading_max.storage_compatibility import _SEALED_PROBE

    exec(_SEALED_PROBE, {})  # noqa: S102 - fixed synthetic compatibility probe


def test_compressed_migration_and_changed_daily_capture_restore_without_source(
    tmp_path, monkeypatch
):
    from trading_max import pack_maintenance, sealed_compression
    from trading_max.backup_repository import atomic_json

    # Exercise streamed large-file handling without a huge synthetic fixture.
    monkeypatch.setattr(sealed_compression, "MAX_BYTES", 1024)
    monkeypatch.setattr(pack_maintenance, "MAX_BYTES", 1024)
    monkeypatch.setattr(sealed_compression, "COLD_BYTES", 1024)
    monkeypatch.setattr(pack_maintenance, "COLD_BYTES", 1024)
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    first = repo.create(state, artifact_encoding="sealed")
    original_manifest = repo.manifest_bytes(first["id"])
    journals = tmp_path / "journals"
    with pytest.raises(ValueError, match="activation"):
        sealed_compression.compress_repository(repo, journals)
    atomic_json(repo.root / physical.COMPRESSION_POLICY, {"schemaVersion": 1, "enabled": True})
    result = sealed_compression.compress_repository(repo, journals)
    assert result["convertedFiles"]
    assert not list(sealed_compression.raw_candidates(repo))
    assert repo.manifest_bytes(first["id"]) == original_manifest
    assert repo.verify(first["id"])["snapshotRunId"] == first["snapshotRunId"]
    with sqlite3.connect(state / "trading_max.db") as db:
        db.execute("INSERT INTO values_table VALUES (29)")
    second = repo.create(state, artifact_encoding="sealed")
    assert second["writtenBytes"] > 0
    assert repo.create(state, artifact_encoding="sealed")["writtenBytes"] == 0
    assert not list(sealed_compression.raw_candidates(repo))
    pack_maintenance.pack_repository(repo, tmp_path / "pack-journals")
    # Large gzip files survive small-object packing and are excluded from backlog.
    assert list(repo.blobs.glob("*/*.gz"))
    assert not list(pack_maintenance.packable_blobs(repo))
    repo.packs.close()
    repo.packs.index.unlink()
    repo.packs.rebuild()
    shutil.rmtree(state)
    for backup, values in [(first, [(17,)]), (second, [(17,), (29,)])]:
        target = tmp_path / backup["id"]
        repo.restore(backup["id"], target)
        assert SnapshotStore(target).latest()
        with sqlite3.connect(target / "trading_max.db") as db:
            assert db.execute("SELECT * FROM values_table").fetchall() == values


def test_large_recovery_compression_resumes_retirement_and_rejects_corruption(
    tmp_path, monkeypatch
):
    from trading_max import sealed_compression
    from trading_max.backup_repository import atomic_json

    monkeypatch.setattr(sealed_compression, "MAX_BYTES", 16)
    repo = BackupRepository(tmp_path / "repository")
    atomic_json(repo.root / physical.COMPRESSION_POLICY, {"schemaVersion": 1, "enabled": True})
    raw = b"synthetic large file" * 20
    digest = hashlib.sha256(raw).hexdigest()
    source = physical.raw_path(repo, digest)
    source.parent.mkdir(parents=True)
    source.write_bytes(raw)
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path == source:
            raise InterruptedError("synthetic interruption")
        return unlink(path, *args, **kwargs)

    journals = tmp_path / "journals"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail)
        with pytest.raises(InterruptedError):
            sealed_compression.compress_repository(repo, journals)
    assert source.read_bytes() == raw
    target = repo.blob_path(digest)
    saved = target.read_bytes()
    target.write_bytes(gzip.compress(b"corrupt"))
    with pytest.raises(ValueError, match="checksum"):
        sealed_compression.compress_repository(repo, journals)
    assert source.exists()
    target.write_bytes(saved)
    sealed_compression.compress_repository(repo, journals)
    assert not source.exists()
    with repo.open_blob(digest) as stream:
        assert stream.read() == raw


def test_small_recovery_migration_rejects_digest_mismatch_without_retiring_original(tmp_path):
    from trading_max.backup_repository import atomic_json
    from trading_max.sealed_compression import compress_repository

    repo = BackupRepository(tmp_path / "repository")
    atomic_json(repo.root / physical.COMPRESSION_POLICY, {"schemaVersion": 1, "enabled": True})
    source = physical.raw_path(repo, "a" * 64)
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic invalid object")
    with pytest.raises(ValueError, match="checksum"):
        compress_repository(repo, tmp_path / "journals")
    assert source.exists()


def test_session_reuses_only_unchanged_verified_sources_and_explicit_verify_is_fresh(
    tmp_path, monkeypatch
):
    from trading_max.recovery_verification import VerificationSession

    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    repo.verification_session = VerificationSession()
    backup = repo.create(state, artifact_encoding="sealed")
    manifest = repo.read_manifest(backup["id"])
    original = repo._verify_full
    calls = []

    def verify(*args):
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(repo, "_verify_full", verify)
    repo._verify(manifest)
    repo._verify(manifest)
    assert not calls
    repo.verify(backup["id"])
    repo.restore(backup["id"], tmp_path / "restored")
    assert len(calls) == 2
    repo.verification_session = VerificationSession()  # New run cannot reuse disk status.
    repo._verify(manifest)
    assert len(calls) == 3
    entry = manifest["files"]["latest.json"]
    path = physical.raw_path(repo, entry["sha256"])
    path.write_bytes(b"x" * path.stat().st_size)
    with pytest.raises(ValueError, match="checksum"):
        repo._verify(manifest)
    assert len(calls) == 4


def test_session_rejects_source_changed_during_full_verification(tmp_path, monkeypatch):
    from trading_max.recovery_verification import VerificationSession

    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    backup = repo.create(state, artifact_encoding="sealed")
    manifest = repo.read_manifest(backup["id"])
    repo.verification_session = VerificationSession()
    original = repo._verify_full

    def verify(*args):
        result = original(*args)
        path = physical.raw_path(repo, manifest["files"]["latest.json"]["sha256"])
        path.write_bytes(path.read_bytes())
        return result

    monkeypatch.setattr(repo, "_verify_full", verify)
    with pytest.raises(ValueError, match="changed during verification"):
        repo._verify(manifest)
    assert not repo.verification_session.proofs


def test_session_detects_compressed_locator_changes(tmp_path):
    from trading_max.recovery_verification import VerificationSession

    repo = BackupRepository(tmp_path / "repository")
    raw = b"synthetic recovery bytes"
    digest = hashlib.sha256(raw).hexdigest()
    repo.packs.add({"blob/" + digest: raw})
    files = {"fixture": {"sha256": digest}}
    before = VerificationSession.fingerprint(repo, files)
    repo.packs.add({"unrelated/catalog": b"synthetic unrelated record"})
    assert VerificationSession.fingerprint(repo, files) == before
    with sqlite3.connect(repo.packs.index) as db:
        db.execute("UPDATE records SET offset=offset+1 WHERE key=?", ("blob/" + digest,))
    assert VerificationSession.fingerprint(repo, files) != before


def test_background_maintenance_progress_and_interrupted_retry_do_not_capture_again(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    service = tmp_path / "service"
    service.mkdir()

    def interrupted(_):
        with exclusive_lock(service / ".deployment.lock"):
            repo._progress("synthetic-maintenance")
            current = json.loads((repo.root / "background-status.json").read_bytes())
            assert current["progress"]["phase"] == "synthetic-maintenance"
            assert current["seconds"] < 60
            raise InterruptedError("synthetic yield")

    first = run_background(repo, state, service=service, maintain=interrupted)
    assert first["status"] == "deferred"
    assert first["maintenancePending"]
    second = run_background(repo, state, service=service, maintain=lambda _: {"complete": True})
    assert second["status"] == "succeeded"
    assert not second["maintenancePending"]
    assert first["lastBackupId"] == second["lastBackupId"]


def test_background_finishes_bounded_backlog_without_duplicate_capture(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    first = run_background(repo, state, maintain=lambda _: {"packing": {"remainingFiles": 2}})
    assert first["maintenancePending"]
    assert first["phase"] == "maintenance-pending"
    second = run_background(repo, state, maintain=lambda _: {"packing": {"remainingFiles": 0}})
    assert not second["maintenancePending"]
    assert first["lastBackupId"] == second["lastBackupId"]


def test_resumes_after_interruption_without_recopying_completed_files(tmp_path, monkeypatch):
    state = tmp_path / "state"
    example(state, extra=260)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)

    def stop(details):
        if details["phase"] == "archiving-physical":
            raise InterruptedError("synthetic interruption")

    repo.progress = stop
    with pytest.raises(InterruptedError):
        physical.archive_checkpoint(repo, captured["id"])
    completed = list((repo.root / "physical").glob("*/*"))
    identities = {p.name: p.stat().st_ino for p in completed}
    assert len(completed) >= 128
    assert not list(repo.snapshots.iterdir())
    assert pending(repo) == [captured["id"]]
    repo.progress = None
    result = physical.archive_checkpoint(repo, captured["id"])
    assert result["reusedFiles"] >= 128
    assert all(
        physical.raw_path(repo, key).stat().st_ino == inode for key, inode in identities.items()
    )
    assert not pending(repo)
    assert physical.archive_checkpoint(repo, captured["id"]) == result


def test_reference_validation_yields_without_publishing_an_incomplete_backup(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)

    def stop(details):
        if details["phase"] == "verifying-descriptor-references":
            assert details["descriptors"] <= details["totalDescriptors"]
            raise InterruptedError("yield during shared-reference validation")

    repo.progress = stop
    with pytest.raises(InterruptedError, match="shared-reference"):
        physical.archive_checkpoint(repo, captured["id"])
    assert pending(repo) == [captured["id"]]
    assert not list(repo.snapshots.iterdir())
    repo.progress = None
    result = physical.archive_checkpoint(repo, captured["id"])
    assert result["archiveStatus"] == "verified"
    assert result["reusedFiles"] == result["files"]


def test_reused_object_corruption_fails_closed_and_preserves_previous_recovery(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    first = repo.create(state, artifact_encoding="sealed")
    manifest = repo.read_manifest(first["id"])
    item = manifest["files"]["trading_max.db"]
    blob = physical.raw_path(repo, item["sha256"])
    content = bytearray(blob.read_bytes())
    content[-1] ^= 1
    blob.write_bytes(content)
    before = set(repo.snapshots.iterdir())
    with pytest.raises(ValueError, match="checksum"):
        repo.create(state, artifact_encoding="sealed")
    assert set(repo.snapshots.iterdir()) == before
    with pytest.raises(ValueError, match="checksum"):
        repo.restore(first["id"], tmp_path / "recovered")
    assert not (tmp_path / "recovered").exists()
    assert (state / "trading_max.db").exists()


def test_checkpoint_detects_tampering_before_resume(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    tree = Path(captured["checkpoint"]).parent / "state"
    (tree / "latest.json").write_text("{}")
    with pytest.raises(ValueError, match="changed before archival"):
        physical.archive_checkpoint(repo, captured["id"])
    assert not list(repo.snapshots.iterdir())


def test_online_checkpoint_includes_uncheckpointed_wal_and_pins_pointer(tmp_path, monkeypatch):
    state = tmp_path / "state"
    old_run, _ = example(state)
    original = checkpoints.copy_independent
    published = False

    def publish_during_copy(source, target):
        nonlocal published
        original(source, target)
        if not published:
            published = True
            store = SnapshotStore(state)
            item = store.artifacts.put_json(key="after.json", payload={"new": True})
            store.publish(scope="accounts", source="synthetic", artifacts=[item])

    monkeypatch.setattr(checkpoints, "copy_independent", publish_during_copy)
    with closing(sqlite3.connect(state / "trading_max.db")) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO values_table VALUES (29)")
        writer.commit()
        repo = BackupRepository(tmp_path / "repository")
        captured = checkpoints.checkpoint(repo, state)
        assert captured["snapshotRunId"] == old_run
        result = physical.archive_checkpoint(repo, captured["id"])
    restored = tmp_path / "recovered"
    repo.restore(result["id"], restored)
    with sqlite3.connect(restored / "trading_max.db") as db:
        assert db.execute("SELECT * FROM values_table").fetchall() == [(17,), (29,)]
    assert SnapshotStore(restored).latest().manifest.run_id == old_run


def test_missing_historical_dependency_prevents_publication(tmp_path):
    state = tmp_path / "state"
    _, old_id = example(state)
    store = SnapshotStore(state)
    item = store.artifacts.put_json(key="new.json", payload={"new": True})
    store.publish(scope="accounts", source="synthetic", artifacts=[item])
    store.artifacts.path_for(old_id).unlink()
    repo = BackupRepository(tmp_path / "repository")
    with pytest.raises(ValueError, match="missing artifact"):
        repo.create(state, artifact_encoding="sealed")
    assert not list(repo.snapshots.iterdir())


def test_legacy_checkpoint_and_journal_stamps_survive_device_change(tmp_path, monkeypatch):
    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    repo.create(state, artifact_encoding="sealed")
    captured = checkpoints.checkpoint(repo, state)
    path = Path(captured["checkpoint"])
    metadata = json.loads(path.read_bytes())
    for entry in metadata["files"].values():
        assert len(entry["checkpointStamp"]) == 5
        entry["checkpointStamp"][0] += 1
        if entry["sourceStamp"] is not None:
            entry["sourceStamp"][0] += 2
    path.write_text(json.dumps(metadata))

    with sqlite3.connect(repo.root / "physical-journal.sqlite3") as db:
        for name, stamp in db.execute("SELECT path, stamp FROM files").fetchall():
            if stamp != "null":
                legacy = json.loads(stamp)
                assert len(legacy) == 5
                legacy[0] += 3
                db.execute("UPDATE files SET stamp=? WHERE path=?", (json.dumps(legacy), name))

    tracked = path.parent / "state/fixture-0.txt"
    calls = []
    digest_file = physical.digest_file

    def track(path):
        if path == tracked:
            calls.append(path)
        return digest_file(path)

    monkeypatch.setattr(physical, "digest_file", track)
    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"
    # The cache is reused for ingest, while independent verification still reads the bytes.
    assert calls == [tracked]
    assert repo.verify(captured["id"])["snapshotRunId"] == captured["snapshotRunId"]


@pytest.mark.parametrize("change", ["bytes", "ctime", "missing"])
def test_real_checkpoint_change_is_rejected(tmp_path, change):
    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    target = Path(captured["checkpoint"]).parent / "state/fixture-0.txt"
    if change == "bytes":
        target.write_text("changed")
    elif change == "ctime":
        original = target.stat()
        target.chmod(0o400 if original.st_mode & 0o200 else 0o600)
        changed = target.stat()
        assert original.st_mtime_ns == changed.st_mtime_ns
        assert original.st_ctime_ns != changed.st_ctime_ns
    else:
        target.unlink()
    with pytest.raises(physical.CheckpointIntegrityError, match=r"fixture-0\.txt"):
        physical.archive_checkpoint(repo, captured["id"])
    assert not list(repo.snapshots.iterdir())


def test_background_rejects_bad_checkpoint_and_archives_next(tmp_path):
    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    older = checkpoints.checkpoint(repo, state)
    invalid = checkpoints.checkpoint(repo, state)
    assert pending(repo) == [invalid["id"], older["id"]]
    rejected_tree = Path(invalid["checkpoint"]).parent / "state"
    (rejected_tree / "fixture-0.txt").write_text("changed")

    result = run_background(repo, state)
    assert result["status"] == "succeeded"
    assert result["lastBackupId"] == older["id"]
    assert result["pending"] == 0
    rejection = result["rejectedCheckpoints"][invalid["id"]]
    assert "fixture-0.txt" in rejection["reason"]
    assert datetime.fromisoformat(rejection["rejectedAt"]).utcoffset() == timedelta(0)
    assert (rejected_tree / "fixture-0.txt").read_text() == "changed"
    assert not repo.manifest_path(invalid["id"]).exists()
    with pytest.raises(physical.CheckpointIntegrityError, match=r"fixture-0\.txt"):
        physical.archive_checkpoint(repo, invalid["id"])
    assert run_background(repo, state)["rejectedCheckpoints"] == result["rejectedCheckpoints"]


def test_new_checkpoint_is_readable_by_the_previous_receipt_contract(tmp_path):
    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    path = Path(captured["checkpoint"])
    metadata = json.loads(path.read_bytes())

    def legacy_stamp(path):
        info = path.stat()
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

    for name, entry in metadata["files"].items():
        assert legacy_stamp(path.parent / "state" / name) == entry["checkpointStamp"]
        if entry["sourceStamp"] is not None:
            assert legacy_stamp(state / name) == entry["sourceStamp"]
        entry["checkpointStamp"] = entry["checkpointStamp"][1:]
        if entry["sourceStamp"] is not None:
            entry["sourceStamp"] = entry["sourceStamp"][1:]
    path.write_text(json.dumps(metadata))
    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"


def test_interrupted_rejection_is_hidden_from_legacy_scanner_before_retry(tmp_path, monkeypatch):
    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    accepted = checkpoints.checkpoint(repo, state)
    invalid = checkpoints.checkpoint(repo, state)
    receipt = Path(invalid["checkpoint"])
    original = receipt.read_bytes()
    (receipt.parent / "state/fixture-0.txt").write_text("changed")
    write = physical.atomic_json

    def interrupted(path, data):
        if path == receipt.parent / physical.CHECKPOINT_ISSUE:
            raise InterruptedError("synthetic interruption before the rejection diagnostic")
        return write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "atomic_json", interrupted)
        assert run_background(repo, state)["status"] == "deferred"
    assert not (receipt.parent / physical.CHECKPOINT_ISSUE).exists()
    preserved = receipt.parent / "checkpoint.rejected.json"
    assert preserved.read_bytes() == original

    # Replay the 1.97.1 scanner immediately, before letting the new worker run.
    legacy_pending = []
    for candidate in sorted((repo.root / "checkpoints").glob("*/checkpoint.json")):
        assert not (candidate.is_symlink() or candidate.parent.is_symlink())
        repo.manifest_path(candidate.parent.name)
        value = json.loads(candidate.read_bytes())
        if not value.get("archived") or (candidate.parent / "state").exists():
            legacy_pending.append(candidate.parent.name)
    assert legacy_pending == [accepted["id"]]

    result = run_background(repo, state)
    assert result["lastBackupId"] == accepted["id"]
    rejection = result["rejectedCheckpoints"][invalid["id"]]
    assert "fixture-0.txt" in rejection["reason"]
    assert datetime.fromisoformat(rejection["rejectedAt"]).utcoffset() == timedelta(0)
    assert preserved.read_bytes() == original
    assert (receipt.parent / "state/fixture-0.txt").read_text() == "changed"


@pytest.mark.parametrize(
    "invalid_manifest",
    [
        [],
        {"artifacts": None},
        {"artifacts": [None]},
        {"artifacts": [{"artifact_id": "a" * 64, "dependency_artifact_ids": None}]},
    ],
)
def test_corrupt_historical_manifest_isolated_and_healthy_checkpoint_archives(
    tmp_path, invalid_manifest
):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    healthy = checkpoints.checkpoint(repo, state)
    relative = Path("snapshots/synthetic-history/manifest.json")
    bad_history = state / relative
    bad_history.parent.mkdir()
    raw = json.dumps(invalid_manifest).encode()
    bad_history.write_bytes(raw)
    broken = checkpoints.checkpoint(repo, state)

    result = run_background(repo, state)
    assert result["status"] == "succeeded"
    assert result["lastBackupId"] == healthy["id"]
    assert repo.manifest_path(healthy["id"]).exists()
    assert "invalid historical snapshot" in result["rejectedCheckpoints"][broken["id"]]["reason"]
    assert not repo.manifest_path(broken["id"]).exists()
    stage = Path(broken["checkpoint"]).parent
    assert (stage / "checkpoint.rejected.json").is_file()
    assert (stage / "state" / relative).read_bytes() == raw


def test_temporary_read_error_in_wrapped_snapshot_validation_is_retryable(tmp_path, monkeypatch):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    latest = Path(captured["checkpoint"]).parent / "state/latest.json"
    read_text = Path.read_text

    def blocked(path, *args, **kwargs):
        if path == latest:
            raise PermissionError("synthetic transient permission error")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", blocked)
        with pytest.raises(physical.SnapshotIntegrityError) as failure:
            run_background(repo, state)
    assert isinstance(failure.value.__cause__, PermissionError)
    assert pending(repo) == [captured["id"]]
    assert (
        json.loads((repo.root / "background-status.json").read_bytes())["rejectedCheckpoints"] == {}
    )
    assert run_background(repo, state)["lastBackupId"] == captured["id"]


def test_progress_value_error_in_validation_is_retryable(tmp_path):
    state = tmp_path / "state"
    example(state, extra=160)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)

    def blocked(details):
        if details["phase"] == "verifying-physical-closure":
            raise ValueError("synthetic progress callback failure")

    repo.progress = blocked
    with pytest.raises(ValueError, match="synthetic progress callback failure"):
        run_background(repo, state)
    assert pending(repo) == [captured["id"]]
    repo.progress = None
    assert run_background(repo, state)["lastBackupId"] == captured["id"]


@pytest.mark.parametrize("failure", ["unreadable", "contradictory"])
def test_bad_receipt_cannot_block_other_checkpoint(tmp_path, monkeypatch, failure):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    healthy = checkpoints.checkpoint(repo, state)
    queued = checkpoints.checkpoint(repo, state)
    path = Path(queued["checkpoint"])
    read_bytes = Path.read_bytes

    def blocked(receipt):
        if receipt == path:
            raise PermissionError("synthetic unreadable receipt")
        return read_bytes(receipt)

    if failure == "unreadable":
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", blocked)
            result = run_background(repo, state)
        assert result["status"] == "deferred"
        assert queued["id"] in result["retryingCheckpoints"]
        assert queued["id"] not in result["rejectedCheckpoints"]
        assert run_background(repo, state)["lastBackupId"] == queued["id"]
    else:
        raw = json.loads(path.read_bytes())
        raw["archived"] = True
        path.write_text(json.dumps(raw))
        result = run_background(repo, state)
        assert "no published manifest" in result["rejectedCheckpoints"][queued["id"]]["reason"]
        assert result["lastBackupId"] == healthy["id"]
        assert (path.parent / "checkpoint.rejected.json").is_file()
    assert repo.manifest_path(healthy["id"]).is_file()


def test_retry_reuses_published_manifest_after_interrupted_receipt_write(tmp_path, monkeypatch):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    receipt = Path(captured["checkpoint"])
    write = physical.atomic_json

    def interrupted(path, data):
        if path == receipt:
            raise InterruptedError("synthetic interruption after manifest publication")
        return write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "atomic_json", interrupted)
        first = run_background(repo, state)
    assert first["status"] == "deferred"
    manifest = repo.manifest_path(captured["id"])
    published = manifest.read_bytes()
    assert not json.loads(receipt.read_bytes()).get("archived")
    assert (receipt.parent / "state").is_dir()
    result = run_background(repo, state)
    assert result["lastBackupId"] == captured["id"]
    assert result["lastSuccessAt"] == json.loads(published)["verification"]["verifiedAt"]
    assert result["rejectedCheckpoints"] == {}
    assert manifest.read_bytes() == published
    assert json.loads(receipt.read_bytes())["archived"]
    assert not (receipt.parent / "state").exists()


def test_published_manifest_recovers_a_missing_receipt(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    physical.archive_checkpoint(repo, captured["id"])
    Path(captured["checkpoint"]).unlink()
    recovered = run_background(repo, state)
    assert recovered["lastBackupId"] == captured["id"]
    assert recovered["rejectedCheckpoints"] == {}
    assert recovered["checkpointIssues"][captured["id"]]["kind"] == "damaged-receipt"
    assert repo.verify(captured["id"])["snapshotRunId"] == captured["snapshotRunId"]
    assert pending(repo) == []


@pytest.mark.parametrize("run_legacy", [False, True], ids=["resume", "rollback-to-1.97.1"])
def test_published_manifest_conflict_preserves_receipt_and_tree(tmp_path, monkeypatch, run_legacy):
    baseline = tmp_path / "baseline"
    if run_legacy:
        git = shutil.which("git")
        source_root = Path(__file__).resolve().parents[3]
        if not git or not (source_root / ".git").exists():
            pytest.skip("rollback integration requires a Git checkout")
        revision = subprocess.run(  # noqa: S603 - Fixed local revision check.
            [git, "cat-file", "-e", "ac6b3658^{commit}"],
            cwd=source_root,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if revision.returncode:
            pytest.skip("rollback integration requires the 1.97.1 revision in local history")
        source = subprocess.run(  # noqa: S603 - Archives a fixed revision from the checkout.
            [git, "archive", "ac6b3658", "backend/src"],
            cwd=source_root,
            capture_output=True,
            check=True,
            timeout=30,
        )
        with tarfile.open(fileobj=io.BytesIO(source.stdout)) as archive:
            archive.extractall(baseline, filter="data")

    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    healthy = checkpoints.checkpoint(repo, state)
    captured = checkpoints.checkpoint(repo, state)
    receipt = Path(captured["checkpoint"])
    write = physical.atomic_json

    def interrupted_publication(path, data):
        if path == receipt:
            raise InterruptedError("synthetic interval after publication")
        return write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "atomic_json", interrupted_publication)
        assert run_background(repo, state)["status"] == "deferred"
    published = repo.manifest_path(captured["id"])
    manifest_hash = physical.digest_file(published)
    published_files = repo.read_manifest(captured["id"])["files"]
    assert "fixture-0.txt" in published_files
    conflicting = json.loads(receipt.read_bytes())
    del conflicting["files"]["fixture-0.txt"]
    original = json.dumps(conflicting).encode()
    receipt.write_bytes(original)
    preserved = receipt.parent / physical.CONFLICT_RECEIPT
    diagnostic = receipt.parent / physical.CHECKPOINT_ISSUE
    synced = False
    sync = physical.sync_directory

    def record_sync(directory):
        nonlocal synced
        sync(directory)
        if directory == receipt.parent and preserved.exists() and not receipt.exists():
            synced = True

    def interrupted_diagnostic(path, data):
        if path == diagnostic:
            raise InterruptedError("synthetic interval before writing the conflict diagnostic")
        return write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "sync_directory", record_sync)
        patch.setattr(physical, "atomic_json", interrupted_diagnostic)
        assert run_background(repo, state)["status"] == "deferred"
    assert synced
    assert not receipt.exists() and not diagnostic.exists()
    assert preserved.read_bytes() == original

    # Run the actual baseline scanner and archive its queue before the new
    # worker can repair the interrupted diagnostic.
    if run_legacy:
        probe = subprocess.run(  # noqa: S603 - Runs fixed probe code against the test repository.
            [
                sys.executable,
                "-c",
                """
import json
import sys
from pathlib import Path
from trading_max import background_backup, physical_recovery
from trading_max.backup_repository import BackupRepository

root, baseline = map(Path, sys.argv[1:])
assert Path(background_backup.__file__).is_relative_to(baseline)
assert Path(physical_recovery.__file__).is_relative_to(baseline)
repository = BackupRepository(root)
queued = background_backup.pending(repository)
results = [physical_recovery.archive_checkpoint(repository, backup_id) for backup_id in queued]
print(json.dumps([(result["id"], result["archiveStatus"]) for result in results]))
""",
                str(repo.root),
                str(baseline),
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(baseline / "backend/src")},
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        )
        assert json.loads(probe.stdout) == [[healthy["id"], "verified"]]
    assert physical.digest_file(published) == manifest_hash
    assert repo.read_manifest(captured["id"])["files"] == published_files

    archived = run_background(repo, state)
    assert captured["id"] not in archived["rejectedCheckpoints"]
    assert archived["checkpointIssues"][captured["id"]]["kind"] == "manifest-conflict"
    assert archived.get("lastBackupId") != captured["id"]
    assert preserved.read_bytes() == original
    assert (receipt.parent / "state/fixture-0.txt").read_text() == "synthetic-0"
    assert physical.digest_file(published) == manifest_hash
    assert repo.read_manifest(captured["id"])["files"] == published_files
    assert repo.verify(captured["id"])["snapshotRunId"] == captured["snapshotRunId"]


@pytest.mark.parametrize("failure", ["missing", "changed", "notadb", "corrupt-page", "destination"])
def test_live_capture_failure_does_not_block_a_stale_checkpoint(tmp_path, monkeypatch, failure):
    state = tmp_path / "state"
    example(state, extra=1)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    receipt = Path(captured["checkpoint"])
    metadata = json.loads(receipt.read_bytes())
    old_date = datetime.now(UTC) - timedelta(hours=48)
    metadata["createdAt"] = old_date.isoformat()
    receipt.write_text(json.dumps(metadata))
    live_database = state / "trading_max.db"
    if failure == "missing":
        live_database.unlink()
    elif failure == "notadb":
        live_database.write_bytes(b"synthetic invalid SQLite header")
    elif failure == "corrupt-page":
        with closing(sqlite3.connect(live_database)) as db:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            page = db.execute(
                "SELECT rootpage FROM sqlite_schema WHERE name='values_table'"
            ).fetchone()[0]
        with live_database.open("r+b") as stream:
            stream.seek((page - 1) * page_size)
            stream.write(b"\xff")
    elif failure == "destination":
        connect = sqlite3.connect

        class BrokenDestination(sqlite3.Connection):
            def execute(self, statement, *args, **kwargs):
                if statement == "PRAGMA journal_mode=DELETE":
                    error = sqlite3.DatabaseError("synthetic destination corruption")
                    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
                    raise error
                return super().execute(statement, *args, **kwargs)

        def connect_with_broken_destination(database, *args, **kwargs):
            if isinstance(database, Path) and database.is_relative_to(repo.root):
                kwargs["factory"] = BrokenDestination
            return connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect_with_broken_destination)
        with pytest.raises(sqlite3.DatabaseError, match="synthetic destination corruption"):
            run_background(repo, state)
        assert pending(repo) == [captured["id"]]
        assert not repo.manifest_path(captured["id"]).exists()
        return
    else:
        copy = checkpoints.copy_independent

        def change_after_capture(source, destination):
            copy(source, destination)
            if source == state / "fixture-0.txt":
                source.write_text("synthetic change during live capture")

        monkeypatch.setattr(checkpoints, "copy_independent", change_after_capture)
    result = run_background(repo, state)
    assert result["lastBackupId"] == captured["id"]
    assert result["lastBackup"]["createdAt"] == old_date.isoformat()
    assert result["captureError"]
    if failure in {"notadb", "corrupt-page"}:
        assert "live checkpoint database is corrupt" in result["captureError"]
    assert not result["rejectedCheckpoints"]


@pytest.mark.parametrize("yield_after_capture", [False, True])
def test_recent_unreadable_receipt_allows_one_fresh_capture(
    tmp_path, monkeypatch, yield_after_capture
):
    state = tmp_path / "state"
    example(state, extra=128 if yield_after_capture else 0)
    repo = BackupRepository(tmp_path / "repository")
    older = checkpoints.checkpoint(repo, state)
    older_receipt = Path(older["checkpoint"])
    metadata = json.loads(older_receipt.read_bytes())
    metadata["createdAt"] = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
    older_receipt.write_text(json.dumps(metadata))
    unreadable = checkpoints.checkpoint(repo, state)
    blocked = Path(unreadable["checkpoint"])
    read_bytes = Path.read_bytes
    fresh = []
    should_yield = yield_after_capture

    def read_receipt(path):
        if path == blocked:
            raise PermissionError("synthetic unreadable recent receipt")
        return read_bytes(path)

    def observe(details):
        if details["phase"] == "checkpoint-published":
            fresh.append(details["id"])
        if should_yield and details["phase"] == "archiving-physical":
            raise TimeoutError("synthetic budget while archiving a fresh checkpoint")

    monkeypatch.setattr(Path, "read_bytes", read_receipt)
    repo.progress = observe
    first = run_background(repo, state)
    assert first["status"] == "deferred"
    assert len(fresh) == 1
    if yield_after_capture:
        assert not repo.manifest_path(fresh[0]).exists()
    else:
        assert first["lastBackupId"] == fresh[0]
    should_yield = False
    second = run_background(repo, state)
    assert fresh == [second["lastBackupId"]]
    assert pending(repo) == [unreadable["id"]]
    assert set(second["retryingCheckpoints"]) == {unreadable["id"]}
    assert repo.manifest_path(older["id"]).exists()


def test_background_status_and_maintenance_keep_the_newest_created_point(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    first = checkpoints.checkpoint(repo, state)
    second = checkpoints.checkpoint(repo, state)
    now = datetime.now(UTC)
    for item, offset in [(first, 1), (second, 2)]:
        path = Path(item["checkpoint"])
        metadata = json.loads(path.read_bytes())
        metadata["createdAt"] = (now - timedelta(minutes=offset)).isoformat()
        path.write_text(json.dumps(metadata))

    published = []
    maintained = []

    def stop_after_first(details):
        if details["phase"] == "backup-published":
            published.append(details["id"])
            raise TimeoutError("synthetic time budget")

    repo.progress = stop_after_first
    deferred = run_background(repo, state)
    assert deferred["status"] == "deferred"
    assert deferred["lastBackupId"] == first["id"]
    assert pending(repo) == [second["id"]]

    def track_publication(details):
        if details["phase"] == "backup-published":
            published.append(details["id"])

    repo.progress = track_publication
    result = run_background(repo, state, maintain=lambda backup: maintained.append(backup["id"]))
    assert published == [first["id"], second["id"]]
    assert result["lastBackupId"] == first["id"]
    assert result["lastBackup"]["createdAt"] == (now - timedelta(minutes=1)).isoformat()
    assert (
        result["lastSuccessAt"] == deferred["lastSuccessAt"] == result["lastBackup"]["verifiedAt"]
    )
    assert maintained == [first["id"]]


def test_background_captures_a_fresh_point_when_entire_backlog_is_stale(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    queued = checkpoints.checkpoint(repo, state)
    path = Path(queued["checkpoint"])
    metadata = json.loads(path.read_bytes())
    metadata["createdAt"] = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    path.write_text(json.dumps(metadata))
    archived = []

    def track_publication(details):
        if details["phase"] == "backup-published":
            archived.append(details["id"])

    repo.progress = track_publication
    result = run_background(repo, state)
    assert archived == [result["lastBackupId"], queued["id"]]
    assert datetime.fromisoformat(result["lastBackup"]["createdAt"]) > datetime.fromisoformat(
        metadata["createdAt"]
    )


def test_background_status_resume_and_idle_are_distinct(tmp_path):
    state = tmp_path / "state"
    example(state, extra=140)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)

    def stop(details):
        if details["phase"] == "archiving-physical":
            raise TimeoutError("synthetic time budget")

    repo.progress = stop
    first = run_background(repo, state)
    assert first["status"] == "deferred"
    assert "lastSuccessAt" not in first
    repo.progress = None
    second = run_background(repo, state)
    assert second["status"] == "succeeded"
    assert second["lastBackupId"] == captured["id"]
    assert second["lastBackup"]["reusedFiles"] >= 128
    third = run_background(repo, state)
    assert third["status"] == "idle"
    assert len(list(repo.snapshots.iterdir())) == 1
    assert json.loads((repo.root / "background-status.json").read_bytes())["status"] == "succeeded"


def test_background_yields_to_deployment_without_discarding_recovery(tmp_path):
    state = tmp_path / "state"
    example(state)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    captured = checkpoints.checkpoint(repo, state)
    with exclusive_lock(service / ".deployment.lock"):
        result = run_background(repo, state, service=service)
    assert result["status"] == "deferred"
    assert pending(repo) == [captured["id"]]
    assert run_background(repo, state, service=service)["status"] == "succeeded"


def test_maintenance_failure_does_not_hide_successful_recovery(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")

    def fail(_):
        raise RuntimeError("synthetic maintenance error")

    result = run_background(repo, state, maintain=fail)
    assert result["status"] == "succeeded"
    assert "synthetic maintenance error" in result["maintenanceError"]
    assert repo.verify(result["lastBackupId"])["snapshotRunId"]


def test_symlinks_are_not_captured_or_followed(tmp_path):
    state = tmp_path / "state"
    example(state)
    (state / "link").symlink_to(state / "trading_max.db")
    repo = BackupRepository(tmp_path / "repository")
    with pytest.raises(ValueError, match="symlink"):
        checkpoints.checkpoint(repo, state)
    assert not pending(repo)


def test_old_logical_recovery_remains_readable_alongside_sealed_points(tmp_path):
    state = tmp_path / "state"
    run_id, _ = example(state)
    repo = BackupRepository(tmp_path / "repository")
    legacy = repo.create(state, artifact_encoding="logical")
    repo.create(state, artifact_encoding="sealed")
    shutil.rmtree(state)
    assert repo.restore(legacy["id"], tmp_path / "legacy")["snapshotRunId"] == run_id


def test_resume_journal_cannot_substitute_another_valid_object(tmp_path):
    state = tmp_path / "state"
    example(state)
    (state / "first.txt").write_text("aaaa")
    (state / "second.txt").write_text("bbbb")
    repo = BackupRepository(tmp_path / "repository")
    one = repo.create(state, artifact_encoding="sealed")
    manifest = repo.read_manifest(one["id"])
    with sqlite3.connect(repo.root / "physical-journal.sqlite3") as db:
        db.execute(
            "UPDATE files SET digest=? WHERE path=?",
            (manifest["files"]["second.txt"]["sha256"], str(state / "first.txt")),
        )
    with pytest.raises(ValueError, match="journal does not match"):
        repo.create(state, artifact_encoding="sealed")
    assert len(list(repo.snapshots.iterdir())) == 1


def test_checkpoint_captures_secondary_sqlite_wal(tmp_path):
    state = tmp_path / "state"
    example(state)
    with closing(sqlite3.connect(state / "secondary.sqlite3")) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE data(value TEXT)")
        writer.execute("INSERT INTO data VALUES ('synthetic')")
        writer.commit()
        repo = BackupRepository(tmp_path / "repository")
        result = repo.create(state, artifact_encoding="sealed")
    restored = tmp_path / "restored"
    repo.restore(result["id"], restored)
    with sqlite3.connect(restored / "secondary.sqlite3") as db:
        assert db.execute("SELECT * FROM data").fetchall() == [("synthetic",)]
    assert not list(restored.glob("*-wal"))


def test_requested_deployment_interrupts_running_archival_and_next_run_resumes(tmp_path):
    import os

    state = tmp_path / "state"
    example(state, extra=140)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    capture = checkpoints.checkpoint(repo, state)
    request = service / ".deployment-request-test.json"

    def request_deploy(details):
        if details["phase"] == "archiving-physical":
            request.write_text(json.dumps({"pid": os.getpid()}))

    repo.progress = request_deploy
    result = run_background(repo, state, service=service)
    assert result["status"] == "deferred"
    assert not repo.manifest_path(capture["id"]).exists()
    request.unlink()
    repo.progress = None
    assert run_background(repo, state, service=service)["status"] == "succeeded"


def test_failed_maintenance_retries_without_another_backup(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")

    def fail(_):
        raise RuntimeError("retry maintenance")

    first = run_background(repo, state, maintain=fail)
    second = run_background(repo, state, maintain=lambda _: {"complete": True})
    assert second["status"] == "succeeded"
    assert second["lastBackupId"] == first["lastBackupId"]
    assert second["maintenanceError"] is None
    assert len(list(repo.snapshots.iterdir())) == 1


def test_interruption_during_copy_leaves_no_partial_authoritative_object(tmp_path, monkeypatch):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    original = physical.copy_independent

    def interrupted(source, target):
        original(source, target)
        raise InterruptedError("interrupted before publication")

    monkeypatch.setattr(physical, "copy_independent", interrupted)
    with pytest.raises(InterruptedError):
        physical.archive_checkpoint(repo, captured["id"])
    assert not list((repo.root / "physical").glob("*/*"))
    assert not list(repo.snapshots.iterdir())
    monkeypatch.setattr(physical, "copy_independent", original)
    assert physical.archive_checkpoint(repo, captured["id"])["snapshotRunId"]


def test_restart_removes_only_owned_unpublished_checkpoint_staging(tmp_path):
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    parent = repo.root / "checkpoints"
    abandoned = parent / ".capture-owned"
    abandoned.mkdir(parents=True)
    (abandoned / "capture.json").write_text(
        json.dumps({"format": checkpoints.FORMAT, "phase": "capturing"})
    )
    (abandoned / "partial").write_text("synthetic incomplete copy")
    unknown = parent / ".capture-unknown"
    unknown.mkdir()
    (unknown / "keep").write_text("unrecognized file")
    checkpoints.checkpoint(repo, state)
    assert not abandoned.exists()
    assert (unknown / "keep").exists()


def test_background_adaptive_budget_scales_after_deferral_and_completes_with_fake_clock(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def advance_run1(details):
        if details["phase"] == "verifying-physical-bytes":
            clock[0] += 1801.0

    repo.progress = advance_run1
    first = run_background(repo, state, max_seconds=1800)
    assert first["status"] == "deferred"
    assert first["reason"] == "time-budget"
    assert first["budgetSeconds"] == 1800.0
    assert first["budgetDeferral"]["checkpointId"] == captured["id"]
    assert first["budgetDeferral"]["count"] == 1
    assert first["budgetDeferral"]["budgetSeconds"] == 1800.0
    assert first["budgetDeferral"]["phase"] == "verifying-physical-bytes"
    assert not repo.manifest_path(captured["id"]).exists()

    clock[0] = 5000.0
    ticked = False

    def advance_run2(details):
        nonlocal ticked
        if not ticked and details["phase"] == "verifying-physical-bytes":
            ticked = True
            # Exceeds the 1800s default budget, fits inside the 3600s adaptive budget.
            clock[0] += 2400.0

    repo.progress = advance_run2
    second = run_background(repo, state, max_seconds=1800)
    assert second["status"] == "succeeded"
    assert second["budgetSeconds"] == 3600.0
    assert second["budgetDeferral"] is None
    assert second["lastBackupId"] == captured["id"]
    assert second["lastBackup"]["reusedFiles"] >= 256
    assert repo.verify(captured["id"])["snapshotRunId"] == captured["snapshotRunId"]


def test_two_consecutive_budget_deferrals_track_stall_and_cap_budget_with_fake_clock(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    repo = BackupRepository(tmp_path / "repository")
    initial = run_background(repo, state, max_seconds=1800)
    assert initial["status"] == "succeeded"

    captured = checkpoints.checkpoint(repo, state)
    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    expected_budgets = [1800.0, 3600.0, 7200.0, 10_800.0]
    for count, expected_budget in enumerate(expected_budgets, 1):
        clock[0] = float(count * 50_000)

        def exceed_budget(details, limit=expected_budget):
            if details["phase"] == "verifying-physical-bytes":
                clock[0] += limit + 1.0

        repo.progress = exceed_budget
        deferred = run_background(repo, state, max_seconds=1800)
        assert deferred["status"] == "deferred"
        assert deferred["reason"] == "time-budget"
        assert deferred["budgetSeconds"] == expected_budget
        assert deferred["budgetDeferral"]["checkpointId"] == captured["id"]
        assert deferred["budgetDeferral"]["count"] == count
        assert deferred["budgetDeferral"]["budgetSeconds"] == expected_budget

    clock[0] = 300_000.0
    ticked = False

    def finish_within_cap(details):
        nonlocal ticked
        if not ticked and details["phase"] == "verifying-physical-bytes":
            ticked = True
            clock[0] += 9000.0

    repo.progress = finish_within_cap
    recovered = run_background(repo, state, max_seconds=1800)
    assert recovered["status"] == "succeeded"
    assert recovered["budgetSeconds"] == 10_800.0
    assert recovered["budgetDeferral"] is None
    assert recovered["lastBackupId"] == captured["id"]


def test_deployment_yield_wins_over_expired_budget_and_preserves_deferral_state(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    captured = checkpoints.checkpoint(repo, state)
    clock = [10.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def exceed_first(details):
        if details["phase"] == "archiving-physical":
            clock[0] += 1801.0

    repo.progress = exceed_first
    first = run_background(repo, state, service=service, max_seconds=1800)
    assert first["status"] == "deferred"
    assert first["reason"] == "time-budget"
    assert first["budgetDeferral"]["count"] == 1

    # A deployment lock before run start preserves the budget deferral count.
    with exclusive_lock(service / ".deployment.lock"):
        busy = run_background(repo, state, service=service, max_seconds=1800)
    assert busy["status"] == "deferred"
    assert busy["reason"] == "deployment-active"
    assert busy["budgetDeferral"]["count"] == 1

    # Even if the clock exceeds the budget on the same tick a deployment is
    # requested, deployment yield must win and must not count as a second budget stall.
    request = service / ".deployment-request-test.json"
    clock[0] = 5000.0
    requested = False

    def request_and_expire(details):
        nonlocal requested
        if not requested and details["phase"] == "archiving-physical":
            requested = True
            request.write_text(json.dumps({"pid": os.getpid()}))
            clock[0] += 4000.0

    repo.progress = request_and_expire
    yielded = run_background(repo, state, service=service, max_seconds=1800)
    assert yielded["status"] == "deferred"
    assert yielded["reason"] == "interrupted"
    assert "deployment" in yielded["error"]
    assert yielded["budgetDeferral"]["checkpointId"] == captured["id"]
    assert yielded["budgetDeferral"]["count"] == 1

    request.unlink()
    clock[0] = 20_000.0
    ticked = False

    def complete_with_adaptive_budget(details):
        nonlocal ticked
        if not ticked and details["phase"] == "verifying-physical-bytes":
            ticked = True
            clock[0] += 2400.0

    repo.progress = complete_with_adaptive_budget
    finished = run_background(repo, state, service=service, max_seconds=1800)
    assert finished["status"] == "succeeded"
    assert finished["budgetSeconds"] == 3600.0
    assert finished["budgetDeferral"] is None
    assert finished["lastBackupId"] == captured["id"]


def test_timeout_after_publication_does_not_record_budget_deferral(tmp_path, monkeypatch):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def timeout_on_published(details):
        if details["phase"] == "backup-published":
            clock[0] += 1801.0

    repo.progress = timeout_on_published
    result = run_background(repo, state, max_seconds=1800)
    assert result["status"] == "deferred"
    assert result["reason"] == "time-budget"
    assert result["error"] == "backup time budget exceeded"
    assert ";" not in result["error"]
    assert result["lastBackupId"] == captured["id"]
    assert result.get("budgetDeferral") is None
    assert result.get("timeBudgetRuns") is None
    assert not backup_stalled(repo.root, result)


def test_manual_archival_clears_stale_budget_deferral_on_next_idle_run(tmp_path, monkeypatch):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    repo = BackupRepository(tmp_path / "repository")
    assert run_background(repo, state)["status"] == "succeeded"
    captured = checkpoints.checkpoint(repo, state)
    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    for step in range(2):
        clock[0] = float(step * 10_000)

        def timeout(details):
            if details["phase"] == "archiving-physical":
                clock[0] += 5000.0

        repo.progress = timeout
        deferred = run_background(repo, state, max_seconds=1800)
        assert deferred["budgetDeferral"]["count"] == step + 1
        assert deferred["timeBudgetRuns"]["count"] == step + 1

    assert backup_stalled(repo.root, deferred)
    repo.progress = None
    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"
    assert not backup_stalled(repo.root, deferred)
    idle = run_background(repo, state, max_seconds=1800)
    assert idle["status"] == "idle"
    assert idle["budgetDeferral"] is None
    assert idle["timeBudgetRuns"] is None
    persisted = json.loads((repo.root / "background-status.json").read_bytes())
    assert persisted["budgetDeferral"] is None
    assert persisted["timeBudgetRuns"] is None


def test_two_run_resume_at_scale_with_adaptive_budget(tmp_path, monkeypatch):
    from trading_max import background_backup

    state = tmp_path / "state"
    run_id, artifact_id = example(state, extra=2500)
    expected_artifact = SnapshotStore(state).artifacts.content_bytes(artifact_id)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state)
    assert captured["files"] > 2500

    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])
    seen_phases_run1 = []

    def run1_clock(details):
        phase = details["phase"]
        if not seen_phases_run1 or seen_phases_run1[-1] != phase:
            seen_phases_run1.append(phase)
        if phase == "verifying-physical-bytes" and details.get("files", 0) >= 256:
            clock[0] += 1801.0

    repo.progress = run1_clock
    first = run_background(repo, state, max_seconds=1800)
    assert first["status"] == "deferred"
    assert first["reason"] == "time-budget"
    assert first["budgetSeconds"] == 1800.0
    assert first["budgetDeferral"]["checkpointId"] == captured["id"]
    assert first["budgetDeferral"]["count"] == 1
    assert "archiving-physical" in seen_phases_run1
    assert "verifying-physical-bytes" in seen_phases_run1
    assert not repo.manifest_path(captured["id"]).exists()

    clock[0] = 5000.0
    seen_phases_run2 = []
    advanced = False

    def run2_clock(details):
        nonlocal advanced
        phase = details["phase"]
        if not seen_phases_run2 or seen_phases_run2[-1] != phase:
            seen_phases_run2.append(phase)
        if not advanced and phase == "verifying-physical-bytes":
            advanced = True
            clock[0] += 2100.0

    repo.progress = run2_clock
    second = run_background(repo, state, max_seconds=1800)
    assert second["status"] == "succeeded"
    assert second["budgetSeconds"] == 3600.0
    assert second["budgetDeferral"] is None
    assert second["lastBackupId"] == captured["id"]
    assert second["lastBackup"]["writtenBytes"] == 0
    assert second["lastBackup"]["reusedFiles"] == captured["files"]
    assert {
        "archiving-physical",
        "checking-recovery-proof",
        "ordering-recovery-reads",
        "verifying-physical-bytes",
        "verifying-physical-closure",
        "backup-published",
    }.issubset(seen_phases_run2)

    shutil.rmtree(state)
    assert repo.verify(captured["id"])["snapshotRunId"] == run_id
    restored = tmp_path / "restored"
    repo.restore(captured["id"], restored)
    assert SnapshotStore(restored).artifacts.content_bytes(artifact_id) == expected_artifact
    assert (restored / "fixture-2499.txt").read_text() == "synthetic-2499"


def test_rollback_to_1_97_2_reads_adaptive_status_and_archives_checkpoint(tmp_path, monkeypatch):
    from trading_max import background_backup

    git = shutil.which("git")
    source_root = Path(__file__).resolve().parents[3]
    if not git or not (source_root / ".git").exists():
        pytest.skip("rollback integration requires a Git checkout")
    revision = subprocess.run(  # noqa: S603 - Fixed local revision check.
        [git, "cat-file", "-e", "31248e27^{commit}"],
        cwd=source_root,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if revision.returncode:
        pytest.skip("rollback integration requires the 1.97.2 revision in local history")
    archive_bytes = subprocess.run(  # noqa: S603 - Archives fixed 1.97.2 revision from checkout.
        [git, "archive", "31248e27", "backend/src", "services/api"],
        cwd=source_root,
        capture_output=True,
        check=True,
        timeout=30,
    )
    baseline = tmp_path / "v1_97_2"
    with tarfile.open(fileobj=io.BytesIO(archive_bytes.stdout)) as archive:
        archive.extractall(baseline, filter="data")

    state = tmp_path / "state"
    example(state, extra=260)
    repo = BackupRepository(tmp_path / "repository")
    assert run_background(repo, state)["status"] == "succeeded"
    captured = checkpoints.checkpoint(repo, state)
    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    for step in range(2):
        clock[0] = float(step * 10_000)

        def expire(details):
            if details["phase"] == "archiving-physical":
                clock[0] += 5000.0

        repo.progress = expire
        deferred = run_background(repo, state, max_seconds=1800)
        assert deferred["budgetDeferral"]["count"] == step + 1

    # Run the real 1.97.2 API backup_freshness reader and 1.97.2 background archiver.
    probe = subprocess.run(  # noqa: S603 - Runs fixed rollback probe against synthetic repo.
        [
            sys.executable,
            "-c",
            """
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from services.api.trading_max_api.routes.system import backup_freshness
from trading_max import background_backup
from trading_max.backup_repository import BackupRepository

repo_root, state_root, baseline_root = map(Path, sys.argv[1:])
assert Path(background_backup.__file__).is_relative_to(baseline_root)
assert Path(backup_freshness.__code__.co_filename).is_relative_to(baseline_root)
freshness = backup_freshness(repo_root, datetime.now(UTC))
repo = BackupRepository(repo_root)
queued = background_backup.pending(repo)
result = background_backup.run_background(repo, state_root)
print(json.dumps({
    "freshnessStatus": freshness.status,
    "queued": queued,
    "resultStatus": result["status"],
    "lastBackupId": result["lastBackupId"],
}))
""",
            str(repo.root),
            str(state),
            str(baseline),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": f"{baseline}:{baseline / 'backend/src'}"},
        capture_output=True,
        check=True,
        text=True,
        timeout=60,
    )
    observed = json.loads(probe.stdout)
    assert observed["freshnessStatus"] == "fresh"
    assert observed["queued"] == [captured["id"]]
    assert observed["resultStatus"] == "succeeded"
    assert observed["lastBackupId"] == captured["id"]
    assert repo.verify(captured["id"])["snapshotRunId"] == captured["snapshotRunId"]

    # 1.97.2 preserves unknown keys (timeBudgetRuns) while updating lastBackupId, and does not
    # write publish-time verification records. The stale pre-rollback streak is superseded, while
    # the unhashed 1.97.2 manifest is conservatively excluded from latest_verified_manifest.
    after_rollback = json.loads((repo.root / "background-status.json").read_bytes())
    assert after_rollback["timeBudgetRuns"]["count"] == 2
    assert after_rollback["lastBackupId"] == captured["id"]
    assert not repo.verification_path(captured["id"]).exists()
    latest = physical.latest_verified_manifest(repo.root)
    assert latest is not None and latest[0] != captured["id"]
    assert not backup_stalled(repo.root, after_rollback)

    later = checkpoints.checkpoint(repo, state)
    clock[0] = 50_000.0

    def expire_once(details):
        if details["phase"] == "archiving-physical":
            clock[0] += 5000.0

    repo.progress = expire_once
    after_upgrade = run_background(repo, state, max_seconds=1800)
    assert after_upgrade["status"] == "deferred"
    assert after_upgrade["reason"] == "time-budget"
    assert after_upgrade["budgetDeferral"]["checkpointId"] == later["id"]
    assert after_upgrade["timeBudgetRuns"]["count"] == 1
    assert after_upgrade["timeBudgetRuns"]["sinceBackupId"] == captured["id"]
    assert not backup_stalled(repo.root, after_upgrade)


def test_reconcile_published_yields_to_deployment_request_and_budget_during_file_scan(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=270)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    captured = checkpoints.checkpoint(repo, state)
    assert captured["files"] >= 277
    receipt = Path(captured["checkpoint"])
    staging = receipt.parent / "state"
    write = physical.atomic_json

    def interrupt_before_receipt(path, data):
        if path == receipt:
            raise InterruptedError("synthetic interruption after manifest publication")
        return write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "atomic_json", interrupt_before_receipt)
        interrupted = run_background(repo, state, service=service, max_seconds=1800)
    assert interrupted["status"] == "deferred"
    assert repo.manifest_path(captured["id"]).is_file()
    assert not json.loads(receipt.read_bytes()).get("archived")
    assert staging.is_dir()

    # Record one prior budget deferral during published-manifest verification so we
    # also confirm that yielding to deployment during reconciliation does not increment it.
    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def exceed_during_verify(details):
        if details["phase"] == "verifying-physical-bytes":
            clock[0] += 1801.0

    repo.progress = exceed_during_verify
    first = run_background(repo, state, service=service, max_seconds=1800)
    assert first["status"] == "deferred"
    assert first["reason"] == "time-budget"
    assert first["budgetSeconds"] == 1800.0
    assert first["budgetDeferral"]["count"] == 1
    assert first["timeBudgetRuns"]["count"] == 1
    assert not backup_stalled(repo.root, first)

    # During per-file reconciliation of the staged tree, create a live deployment
    # request on the first staged file and advance the synthetic clock 1 s per file.
    clock[0] = 5000.0
    repo.progress = None
    request = service / ".deployment-request-reconcile.json"
    original_digest = physical.digest_file
    staged_reads = 0

    def digest_with_deployment_request(path):
        nonlocal staged_reads
        if path.is_relative_to(staging):
            staged_reads += 1
            if staged_reads == 1:
                request.write_text(json.dumps({"pid": os.getpid()}))
            clock[0] += 1.0
        return original_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", digest_with_deployment_request)
        yielded = run_background(repo, state, service=service, max_seconds=1800)
    assert yielded["status"] == "deferred"
    assert yielded["reason"] == "interrupted"
    assert "deployment" in yielded["error"]
    assert 1 <= staged_reads < 10
    assert yielded["budgetDeferral"]["checkpointId"] == captured["id"]
    assert yielded["budgetDeferral"]["count"] == 1
    assert yielded["timeBudgetRuns"]["count"] == 1
    assert not backup_stalled(repo.root, yielded)
    assert not json.loads(receipt.read_bytes()).get("archived")
    assert staging.is_dir()
    with exclusive_lock(repo.lock):
        pass

    # After the deployment finishes, exceeding the time budget during per-file
    # reconciliation defers cleanly with time-budget and still releases the lock.
    request.unlink()
    clock[0] = 20_000.0
    budget_reads = 0

    def digest_with_budget_expiry(path):
        nonlocal budget_reads
        if path.is_relative_to(staging):
            budget_reads += 1
            if budget_reads == 1:
                clock[0] += 3601.0
        return original_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", digest_with_budget_expiry)
        timed_out = run_background(repo, state, service=service, max_seconds=1800)
    assert timed_out["status"] == "deferred"
    assert timed_out["reason"] == "time-budget"
    assert timed_out["budgetSeconds"] == 3600.0
    assert timed_out["budgetDeferral"]["count"] == 2
    assert timed_out["timeBudgetRuns"]["count"] == 2
    assert timed_out["budgetDeferral"]["phase"] == "reconciling-published-checkpoint"
    assert backup_stalled(repo.root, timed_out)
    assert 1 <= budget_reads < 10
    with exclusive_lock(repo.lock):
        pass

    # Without interference, reconciliation completes and publishes the terminal receipt.
    clock[0] = 40_000.0
    finished = run_background(repo, state, service=service, max_seconds=1800)
    assert finished["status"] == "succeeded"
    assert finished["budgetSeconds"] == 7200.0
    assert finished["budgetDeferral"] is None
    assert finished["timeBudgetRuns"] is None
    assert not backup_stalled(repo.root, finished)
    assert finished["lastBackupId"] == captured["id"]
    assert physical.has_verified_terminal_receipt(repo.root, captured["id"])
    assert not staging.exists()


def test_os_etimedout_during_archival_does_not_trigger_budget_scaling_or_stall(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    repo = BackupRepository(tmp_path / "repository")
    assert run_background(repo, state, max_seconds=1800)["status"] == "succeeded"
    captured = checkpoints.checkpoint(repo, state)
    staging = Path(captured["checkpoint"]).parent / "state"
    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    original_digest = physical.digest_file

    def raise_etimedout(path):
        if path.is_relative_to(staging):
            clock[0] += 0.002
            raise TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
        return original_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", raise_etimedout)
        first = run_background(repo, state, max_seconds=1800)
        clock[0] += 10.0
        second = run_background(repo, state, max_seconds=1800)

    for outcome in (first, second):
        assert outcome["status"] == "deferred"
        assert outcome["reason"] == "timeout"
        assert outcome["reason"] != "time-budget"
        assert outcome["budgetSeconds"] == 1800.0
        assert outcome.get("budgetDeferral") is None
        assert outcome.get("timeBudgetRuns") is None
        assert not backup_stalled(repo.root, outcome)
        assert os.strerror(errno.ETIMEDOUT) in outcome["error"]
        assert outcome["lastError"] == outcome["error"]
    assert pending(repo) == [captured["id"]]

    # Once the underlying I/O timeout clears, archival finishes at the base budget.
    clock[0] += 10.0
    recovered = run_background(repo, state, max_seconds=1800)
    assert recovered["status"] == "succeeded"
    assert recovered["budgetSeconds"] == 1800.0
    assert recovered["lastBackupId"] == captured["id"]
    assert recovered.get("budgetDeferral") is None
    assert recovered.get("timeBudgetRuns") is None


def test_interleaved_archival_failure_breaks_consecutive_stall_while_preserving_budget_scale(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    assert run_background(repo, state, service=service, max_seconds=1800)["status"] == "succeeded"
    captured = checkpoints.checkpoint(repo, state)
    staging = Path(captured["checkpoint"]).parent / "state"
    clock = [10.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    # Run 1: real budget exhaustion at 1800 s -> timeBudgetRuns=1, budgetDeferral=1.
    def exceed_budget(limit):
        def callback(details):
            if details["phase"] == "verifying-physical-bytes":
                clock[0] += limit + 1.0

        return callback

    repo.progress = exceed_budget(1800.0)
    run1 = run_background(repo, state, service=service, max_seconds=1800)
    assert run1["status"] == "deferred"
    assert run1["reason"] == "time-budget"
    assert run1["error"] == "backup time budget exceeded"
    assert ";" not in run1["error"]
    assert run1["budgetSeconds"] == 1800.0
    assert run1["budgetDeferral"]["count"] == 1
    assert run1["timeBudgetRuns"]["count"] == 1
    assert not backup_stalled(repo.root, run1)

    # Run 2: hard archival failure (EIO -> status=failed) resets the consecutive
    # time-budget streak while keeping per-checkpoint budget scaling intact.
    clock[0] = 5000.0
    repo.progress = None
    original_digest = physical.digest_file

    def raise_eio(path):
        if path.is_relative_to(staging):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return original_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", raise_eio)
        with pytest.raises(OSError) as exc_info:
            run_background(repo, state, service=service, max_seconds=1800)
    assert exc_info.value.errno == errno.EIO
    after_eio = json.loads((repo.root / "background-status.json").read_bytes())
    assert after_eio["status"] == "failed"
    assert after_eio["budgetSeconds"] == 3600.0
    assert after_eio["budgetDeferral"]["checkpointId"] == captured["id"]
    assert after_eio["budgetDeferral"]["count"] == 1
    assert after_eio["timeBudgetRuns"] is None
    assert not backup_stalled(repo.root, after_eio)

    # Run 3: real budget exhaustion at 3600 s -> NOT consecutive with Run 1.
    clock[0] = 15_000.0
    repo.progress = exceed_budget(3600.0)
    run3 = run_background(repo, state, service=service, max_seconds=1800)
    assert run3["status"] == "deferred"
    assert run3["reason"] == "time-budget"
    assert run3["budgetSeconds"] == 3600.0
    assert run3["budgetDeferral"]["count"] == 2
    assert run3["timeBudgetRuns"]["count"] == 1
    assert not backup_stalled(repo.root, run3)

    # Deferrals for any other reason (I/O timeout, deployment yield, signal) neither count nor reset.
    clock[0] = 25_000.0
    repo.progress = None

    def raise_etimedout(path):
        if path.is_relative_to(staging):
            clock[0] += 0.002
            raise TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
        return original_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", raise_etimedout)
        io_timeout = run_background(repo, state, service=service, max_seconds=1800)
    assert io_timeout["status"] == "deferred"
    assert io_timeout["reason"] == "timeout"
    assert io_timeout["budgetSeconds"] == 7200.0
    assert io_timeout["budgetDeferral"]["count"] == 2
    assert io_timeout["timeBudgetRuns"]["count"] == 1
    assert not backup_stalled(repo.root, io_timeout)

    with exclusive_lock(service / ".deployment.lock"):
        busy = run_background(repo, state, service=service, max_seconds=1800)
    assert busy["status"] == "deferred"
    assert busy["reason"] == "deployment-active"
    assert busy["budgetDeferral"]["count"] == 2
    assert busy["timeBudgetRuns"]["count"] == 1

    def sigterm_during_verify(details):
        if details["phase"] == "verifying-physical-bytes":
            raise InterruptedError("background backup interrupted; durable progress retained")

    clock[0] = 50_000.0
    repo.progress = sigterm_during_verify
    signaled = run_background(repo, state, service=service, max_seconds=1800)
    assert signaled["status"] == "deferred"
    assert signaled["reason"] == "interrupted"
    assert signaled["budgetDeferral"]["count"] == 2
    assert signaled["timeBudgetRuns"]["count"] == 1
    assert not backup_stalled(repo.root, signaled)

    # Run 4: consecutive budget exhaustion at 7200 s -> count=2 (stalled).
    clock[0] = 60_000.0
    repo.progress = exceed_budget(7200.0)
    run4 = run_background(repo, state, service=service, max_seconds=1800)
    assert run4["status"] == "deferred"
    assert run4["reason"] == "time-budget"
    assert run4["budgetSeconds"] == 7200.0
    assert run4["budgetDeferral"]["count"] == 3
    assert run4["timeBudgetRuns"]["count"] == 2
    assert backup_stalled(repo.root, run4)

    # Damaged-manifest retry is a non-budget deferral: neither counts nor resets.
    corrupt_manifest = repo.manifest_path(captured["id"])
    corrupt_manifest.write_text("{}")
    clock[0] = 70_000.0
    repo.progress = None
    damaged_retry = run_background(repo, state, service=service, max_seconds=1800)
    assert damaged_retry["status"] == "deferred"
    assert captured["id"] in damaged_retry["retryingCheckpoints"]
    assert damaged_retry["budgetDeferral"]["count"] == 3
    assert damaged_retry["timeBudgetRuns"]["count"] == 2
    assert backup_stalled(repo.root, damaged_retry)
    assert "published checkpoint manifest unavailable" in damaged_retry["lastError"]

    corrupt_manifest.unlink()
    clock[0] = 80_000.0
    repo.progress = exceed_budget(10_800.0)
    post_repair_timeout = run_background(repo, state, service=service, max_seconds=1800)
    assert post_repair_timeout["status"] == "deferred"
    assert post_repair_timeout["reason"] == "time-budget"
    assert post_repair_timeout["budgetSeconds"] == 10_800.0
    assert post_repair_timeout["budgetDeferral"]["count"] == 4
    assert post_repair_timeout["timeBudgetRuns"]["count"] == 3
    assert backup_stalled(repo.root, post_repair_timeout)

    # Succeeds within the 10800 s cap and clears both budgetDeferral and timeBudgetRuns.
    clock[0] = 95_000.0
    ticked = False

    def complete_within_cap(details):
        nonlocal ticked
        if not ticked and details["phase"] == "verifying-physical-bytes":
            ticked = True
            clock[0] += 8000.0

    repo.progress = complete_within_cap
    recovered = run_background(repo, state, service=service, max_seconds=1800)
    assert recovered["status"] == "succeeded"
    assert recovered["budgetSeconds"] == 10_800.0
    assert recovered["budgetDeferral"] is None
    assert recovered["timeBudgetRuns"] is None
    assert not backup_stalled(repo.root, recovered)
    assert recovered["lastBackupId"] == captured["id"]

    # Explicit isolation of a stalled checkpoint ends status=failed and clears both fields.
    isolated_cp = checkpoints.checkpoint(repo, state)
    for step, limit in enumerate((1800.0, 3600.0), 1):
        clock[0] = float(120_000 + step * 20_000)
        repo.progress = exceed_budget(limit)
        stalled_run = run_background(repo, state, service=service, max_seconds=1800)
        assert backup_stalled(repo.root, stalled_run) is (step >= 2)
    repo.progress = None
    (Path(isolated_cp["checkpoint"]).parent / "state" / "fixture-0.txt").write_text("tampered")
    clock[0] = 200_000.0
    isolated = run_background(repo, state, service=service, max_seconds=1800)
    assert isolated["status"] == "failed"
    assert isolated_cp["id"] in isolated["rejectedCheckpoints"]
    assert isolated["budgetDeferral"] is None
    assert isolated["timeBudgetRuns"] is None
    assert not backup_stalled(repo.root, isolated)


@pytest.mark.parametrize(
    "scenario",
    [
        "same_checkpoint_twice",
        "different_checkpoints_two_timeouts",
        "different_checkpoints_second_timeout_preserves_stall",
        "different_checkpoints_newer_succeeds_clears_stall",
        "different_checkpoints_older_archived_keeps_stall",
        "damaged_manifest_retries",
        "direct_manual_archive_checkpoint",
        "direct_manual_create_physical",
        "direct_manual_create_logical",
        "direct_manual_create_sealed",
        "direct_manual_create_catalog_packed",
        "direct_manual_deployment_checkpoint",
        "direct_manual_publish_between_timeouts",
        "deployment_yield_signal_and_io_in_between",
        "rollback_1_97_2_status_files",
    ],
)
def test_backup_stalled_durable_disk_scenarios(tmp_path, monkeypatch, scenario):
    from trading_max import background_backup
    from trading_max import pack_maintenance as packs

    state = tmp_path / "state"
    example(state, extra=260)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    if scenario == "direct_manual_create_catalog_packed":
        packs.enable(repo.root)

    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def exceed_budget(limit: float):
        def callback(details):
            if details["phase"] == "verifying-physical-bytes":
                clock[0] += limit + 1.0

        return callback

    def run_timeout(limit: float) -> dict:
        clock[0] += 20_000.0
        repo.progress = exceed_budget(limit)
        result = run_background(repo, state, service=service, max_seconds=1800)
        assert result["status"] == "deferred"
        assert result["reason"] == "time-budget"
        assert result["budgetSeconds"] == limit
        return result

    older_cp = None
    if scenario == "different_checkpoints_older_archived_keeps_stall":
        older_cp = checkpoints.checkpoint(repo, state, label="older-before-success")
        # Publish baseline R0 directly so older_cp remains unarchived and strictly older than R0.
        baseline_cp = checkpoints.checkpoint(repo, state, label="baseline")
        repo.progress = None
        baseline_result = physical.archive_checkpoint(repo, baseline_cp["id"])
        status_file = repo.root / "background-status.json"
        status_file.write_text(
            json.dumps(
                {
                    "status": "succeeded",
                    "lastBackupId": baseline_result["id"],
                    "lastBackup": baseline_result,
                    "lastSuccessAt": baseline_result["verifiedAt"],
                }
            )
        )
    else:
        baseline = run_background(repo, state, service=service, max_seconds=1800)
        assert baseline["status"] == "succeeded"

    if scenario == "same_checkpoint_twice":
        checkpoints.checkpoint(repo, state)
        r1 = run_timeout(1800.0)
        assert not backup_stalled(repo.root, r1)
        r2 = run_timeout(3600.0)
        assert backup_stalled(repo.root, r2)
        repo.progress = None
        recovered = run_background(repo, state, service=service, max_seconds=1800)
        assert recovered["status"] == "succeeded"
        assert not backup_stalled(repo.root, recovered)
        return

    if scenario == "different_checkpoints_two_timeouts":
        checkpoints.checkpoint(repo, state, label="cp-a")
        r1 = run_timeout(1800.0)
        assert not backup_stalled(repo.root, r1)
        checkpoints.checkpoint(repo, state, label="deployment")
        r2 = run_timeout(1800.0)
        assert r2["timeBudgetRuns"]["count"] == 2
        assert backup_stalled(repo.root, r2)
        return

    if scenario == "different_checkpoints_second_timeout_preserves_stall":
        cp_a = checkpoints.checkpoint(repo, state, label="cp-a")
        assert not backup_stalled(repo.root, run_timeout(1800.0))
        assert backup_stalled(repo.root, run_timeout(3600.0))
        repo.manifest_path(cp_a["id"]).write_text("{}")
        repo.progress = None
        for _ in range(2):
            retrying = run_background(repo, state, service=service, max_seconds=1800)
            assert cp_a["id"] in retrying["retryingCheckpoints"]
            assert backup_stalled(repo.root, retrying)
        cp_b = checkpoints.checkpoint(repo, state, label="deployment")
        assert backup_stalled(repo.root, retrying)
        b_timeout = run_timeout(1800.0)
        assert b_timeout["budgetDeferral"]["checkpointId"] == cp_b["id"]
        assert b_timeout["budgetDeferral"]["count"] == 1
        assert b_timeout["timeBudgetRuns"]["count"] == 3
        assert backup_stalled(repo.root, b_timeout)
        return

    if scenario == "different_checkpoints_newer_succeeds_clears_stall":
        cp_a = checkpoints.checkpoint(repo, state, label="cp-a")
        assert not backup_stalled(repo.root, run_timeout(1800.0))
        assert backup_stalled(repo.root, run_timeout(3600.0))
        repo.manifest_path(cp_a["id"]).write_text("{}")
        cp_b = checkpoints.checkpoint(repo, state, label="deployment")
        repo.progress = None
        mixed = run_background(repo, state, service=service, max_seconds=1800)
        assert mixed["status"] == "deferred"
        assert mixed["lastBackupId"] == cp_b["id"]
        assert cp_a["id"] in mixed["retryingCheckpoints"]
        assert mixed["timeBudgetRuns"] is None
        assert not backup_stalled(repo.root, mixed)
        assert repo.verify(cp_b["id"])["snapshotRunId"] == cp_b["snapshotRunId"]
        return

    if scenario == "different_checkpoints_older_archived_keeps_stall":
        assert older_cp is not None
        checkpoints.checkpoint(repo, state, label="cp-a")
        assert not backup_stalled(repo.root, run_timeout(1800.0))
        stalled = run_timeout(3600.0)
        assert backup_stalled(repo.root, stalled)
        repo.progress = None
        assert physical.archive_checkpoint(repo, older_cp["id"])["archiveStatus"] == "verified"
        assert backup_stalled(repo.root, stalled)
        return

    if scenario == "damaged_manifest_retries":
        cp_a = checkpoints.checkpoint(repo, state, label="cp-a")
        assert not backup_stalled(repo.root, run_timeout(1800.0))
        stalled = run_timeout(3600.0)
        assert backup_stalled(repo.root, stalled)
        manifest_path = repo.manifest_path(cp_a["id"])
        manifest_path.write_text("{}")
        assert backup_stalled(repo.root, stalled)
        repo.progress = None
        for _ in range(2):
            retrying = run_background(repo, state, service=service, max_seconds=1800)
            assert retrying["status"] == "deferred"
            assert cp_a["id"] in retrying["retryingCheckpoints"]
            assert retrying["timeBudgetRuns"]["count"] == 2
            assert backup_stalled(repo.root, retrying)
        manifest_path.unlink()
        assert backup_stalled(repo.root, retrying)
        assert physical.archive_checkpoint(repo, cp_a["id"])["archiveStatus"] == "verified"
        assert not backup_stalled(repo.root, retrying)
        return

    if scenario in {
        "direct_manual_archive_checkpoint",
        "direct_manual_create_physical",
        "direct_manual_create_logical",
        "direct_manual_create_sealed",
        "direct_manual_create_catalog_packed",
        "direct_manual_deployment_checkpoint",
    }:
        cp_a = checkpoints.checkpoint(repo, state, label="cp-a")
        assert not backup_stalled(repo.root, run_timeout(1800.0))
        stalled = run_timeout(3600.0)
        assert backup_stalled(repo.root, stalled)
        repo.progress = None
        if scenario == "direct_manual_archive_checkpoint":
            assert physical.archive_checkpoint(repo, cp_a["id"])["archiveStatus"] == "verified"
        elif scenario == "direct_manual_create_physical":
            repo.create(state, artifact_encoding="physical")
        elif scenario == "direct_manual_create_logical":
            repo.create(state, artifact_encoding="logical")
        elif scenario in {"direct_manual_create_sealed", "direct_manual_create_catalog_packed"}:
            created = repo.create(state, artifact_encoding="sealed")
            if scenario == "direct_manual_create_catalog_packed":
                raw = json.loads(repo.manifest_path(created["id"]).read_bytes())
                assert raw["$format"] == "trading-max-backup-catalog-v1"
        else:
            deploy_cp = checkpoints.checkpoint(repo, state, label="deployment")
            assert backup_stalled(repo.root, stalled)
            assert physical.archive_checkpoint(repo, deploy_cp["id"])["archiveStatus"] == "verified"
        assert not backup_stalled(repo.root, stalled)
        return

    if scenario == "direct_manual_publish_between_timeouts":
        checkpoints.checkpoint(repo, state, label="cp-a")
        assert not backup_stalled(repo.root, run_timeout(1800.0))
        repo.progress = None
        manual = repo.create(state, artifact_encoding="physical")
        checkpoints.checkpoint(repo, state, label="cp-b")
        r2 = run_timeout(1800.0)
        assert r2["timeBudgetRuns"]["count"] == 1
        assert r2["timeBudgetRuns"]["sinceBackupId"] == manual["id"]
        assert not backup_stalled(repo.root, r2)
        r3 = run_timeout(3600.0)
        assert r3["timeBudgetRuns"]["count"] == 2
        assert backup_stalled(repo.root, r3)
        return

    if scenario == "deployment_yield_signal_and_io_in_between":
        cp_a = checkpoints.checkpoint(repo, state, label="cp-a")
        staging = Path(cp_a["checkpoint"]).parent / "state"
        assert not backup_stalled(repo.root, run_timeout(1800.0))

        with exclusive_lock(service / ".deployment.lock"):
            busy = run_background(repo, state, service=service, max_seconds=1800)
        assert busy["reason"] == "deployment-active"
        assert busy["timeBudgetRuns"]["count"] == 1
        assert not backup_stalled(repo.root, busy)

        request = service / ".deployment-request-yield.json"
        request.write_text(json.dumps({"pid": os.getpid()}))
        repo.progress = None
        dep_yield = run_background(repo, state, service=service, max_seconds=1800)
        request.unlink()
        assert dep_yield["reason"] == "interrupted"
        assert dep_yield["timeBudgetRuns"]["count"] == 1
        assert not backup_stalled(repo.root, dep_yield)

        def raise_sigterm(details):
            if details["phase"] == "verifying-physical-bytes":
                raise InterruptedError("sigterm yield")

        repo.progress = raise_sigterm
        sig_yield = run_background(repo, state, service=service, max_seconds=1800)
        assert sig_yield["reason"] == "interrupted"
        assert sig_yield["timeBudgetRuns"]["count"] == 1

        def raise_sigint(details):
            if details["phase"] == "verifying-physical-bytes":
                raise KeyboardInterrupt("sigint yield")

        repo.progress = raise_sigint
        with pytest.raises(KeyboardInterrupt):
            run_background(repo, state, service=service, max_seconds=1800)
        after_sigint = json.loads((repo.root / "background-status.json").read_bytes())
        assert after_sigint["status"] == "deferred"
        assert after_sigint["reason"] == "interrupted"
        assert after_sigint["timeBudgetRuns"]["count"] == 1

        original_digest = physical.digest_file

        def raise_etimedout(path):
            if path.is_relative_to(staging):
                raise TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
            return original_digest(path)

        repo.progress = None
        with monkeypatch.context() as patch:
            patch.setattr(physical, "digest_file", raise_etimedout)
            io_yield = run_background(repo, state, service=service, max_seconds=1800)
        assert io_yield["reason"] == "timeout"
        assert io_yield["timeBudgetRuns"]["count"] == 1
        assert not backup_stalled(repo.root, io_yield)

        stalled = run_timeout(3600.0)
        assert stalled["timeBudgetRuns"]["count"] == 2
        assert backup_stalled(repo.root, stalled)

        with exclusive_lock(service / ".deployment.lock"):
            still_stalled = run_background(repo, state, service=service, max_seconds=1800)
        assert backup_stalled(repo.root, still_stalled)
        return

    assert scenario == "rollback_1_97_2_status_files"
    cp_a = checkpoints.checkpoint(repo, state, label="cp-a")
    assert not backup_stalled(repo.root, run_timeout(1800.0))
    stalled = run_timeout(3600.0)
    assert backup_stalled(repo.root, stalled)

    # Pure 1.97.2 status file (no timeBudgetRuns) never reports stalled.
    pure_1972 = {
        "status": "deferred",
        "phase": "resume-pending",
        "lastBackupId": stalled["lastBackupId"],
        "lastBackup": stalled["lastBackup"],
        "lastSuccessAt": stalled["lastSuccessAt"],
        "error": "backup time budget exceeded; inspect progress before retrying",
        "lastError": "backup time budget exceeded; inspect progress before retrying",
    }
    assert not backup_stalled(repo.root, pure_1972)

    # 1.97.2 rollback success updates lastBackupId/lastBackup without clearing timeBudgetRuns.
    newer_id = "20261203T235959Z-fedcba987654"
    rollback_succeeded = {
        **stalled,
        "status": "succeeded",
        "lastBackupId": newer_id,
        "lastBackup": {
            "id": newer_id,
            "createdAt": "2026-12-03T23:59:59+00:00",
            "verifiedAt": "2026-12-03T23:59:59+00:00",
        },
        "lastSuccessAt": "2026-12-03T23:59:59+00:00",
    }
    assert not backup_stalled(repo.root, rollback_succeeded)

    # 1.97.2 rollback failure leaves stale timeBudgetRuns behind; status=failed clears it.
    rollback_failed = {**stalled, "status": "failed", "error": "OSError: synthetic"}
    assert not backup_stalled(repo.root, rollback_failed)

    # 1.97.2 rollback deferral keeps the same lastBackupId with no newer manifest -> still stalled.
    rollback_deferred = {
        **stalled,
        "status": "deferred",
        "reason": None,
        "error": "backup yielded to deployment; checkpoint retained",
    }
    assert backup_stalled(repo.root, rollback_deferred)


def test_large_plain_manifest_bounded_verification(tmp_path):
    backup_id = "20261203T140000Z-abcdef012345"
    since = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    entry = {"mode": 384, "sha256": "0" * 64, "size": 12, "sqlite": False}
    files = {"trading_max.db": {**entry, "sqlite": True}}
    # > 2 MiB plain canonical manifest exercises the bounded head+tail header parser.
    for index in range(25_000):
        files[f"artifacts/json-chunks/ab/chunk-{index:05d}.gz"] = entry
    manifest = {
        "schemaVersion": 1,
        "artifactEncoding": "sealed",
        "id": backup_id,
        "createdAt": "2026-12-03T14:00:00+00:00",
        "sourceState": "/synthetic/state",
        "label": "manual",
        "files": files,
        "verification": {
            "files": len(files),
            "logicalBytes": 12 * len(files),
            "snapshotRunId": "run-large",
            "verifiedAt": "2026-12-03T14:15:00+00:00",
        },
    }
    manifest_path = snapshots / f"{backup_id}.json"
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    assert len(raw) > 2 * 1024 * 1024
    manifest_path.write_bytes(raw)

    status = {
        "status": "deferred",
        "reason": "time-budget",
        "lastBackup": {"createdAt": since.isoformat()},
        "timeBudgetRuns": {
            "count": 2,
            "sinceBackupId": None,
            "sinceCreatedAt": since.isoformat(),
            "lastEndedAt": "2026-12-03T13:30:00+00:00",
        },
    }
    # Without a durable publish-time verification record, even a valid manifest keeps stalled.
    assert backup_stalled(tmp_path, status)

    verifications = tmp_path / "verifications"
    verifications.mkdir()
    (verifications / f"{backup_id}.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "id": backup_id,
                "createdAt": manifest["createdAt"],
                "verifiedAt": manifest["verification"]["verifiedAt"],
                "manifestSha256": hashlib.sha256(raw).hexdigest(),
                "manifestBytes": len(raw),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    assert not backup_stalled(tmp_path, status)

    # Flipping a single hex digit in one file digest keeps valid JSON and identical byte length,
    # yet fails the publish-time manifest SHA-256 check and keeps stalled.
    flipped_digest = raw.replace(
        b'"sha256":"' + b"0" * 64 + b'"', b'"sha256":"1' + b"0" * 63 + b'"', 1
    )
    assert len(flipped_digest) == len(raw) and flipped_digest != raw
    manifest_path.write_bytes(flipped_digest)
    assert backup_stalled(tmp_path, status)

    # Corrupting a single byte in the middle of the > 2 MiB plain manifest must fail closed.
    mid = len(raw) // 2
    corrupt_mid = bytearray(raw)
    corrupt_mid[mid] = 0x00
    manifest_path.write_bytes(bytes(corrupt_mid))
    with pytest.raises(json.JSONDecodeError):
        json.loads(manifest_path.read_bytes())
    assert backup_stalled(tmp_path, status)

    # Valid JSON in the middle that breaks manifest entry invariants must also fail closed.
    bad_size = raw.replace(b'"size":12', b'"size":13', 1)
    assert len(bad_size) == len(raw)
    manifest_path.write_bytes(bad_size)
    assert backup_stalled(tmp_path, status)

    # Truncating the tail of the large manifest must fail closed and keep stalled.
    manifest_path.write_bytes(raw[:-20])
    assert backup_stalled(tmp_path, status)

    # Restoring the exact verified manifest bytes clears stalled again.
    manifest_path.write_bytes(raw)
    assert not backup_stalled(tmp_path, status)


def test_damaged_catalog_and_large_plain_manifests_do_not_clear_stalled(tmp_path, monkeypatch):
    from trading_max import background_backup
    from trading_max import pack_maintenance as packs

    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def stall_repo(repo: BackupRepository, state: Path, service: Path) -> dict:
        baseline = run_background(repo, state, service=service, max_seconds=1800)
        assert baseline["status"] == "succeeded"
        checkpoints.checkpoint(repo, state, label="cp-stall")
        stalled = None
        for limit in (1800.0, 3600.0):
            clock[0] += 20_000.0

            def exceed(details, budget=limit):
                if details["phase"] == "verifying-physical-bytes":
                    clock[0] += budget + 1.0

            repo.progress = exceed
            stalled = run_background(repo, state, service=service, max_seconds=1800)
            assert stalled["status"] == "deferred"
            assert stalled["reason"] == "time-budget"
        repo.progress = None
        assert stalled is not None
        assert backup_stalled(repo.root, stalled)
        return stalled

    # 1. Catalog-packed repository: flipping one char in descriptor sha256 must keep stalled.
    state_cat = tmp_path / "state-cat"
    example(state_cat, extra=260)
    service_cat = tmp_path / "service-cat"
    service_cat.mkdir()
    repo_cat = BackupRepository(service_cat / "backups/repository")
    packs.enable(repo_cat.root)
    stalled_cat = stall_repo(repo_cat, state_cat, service_cat)
    original_cat_status = (repo_cat.root / "background-status.json").read_bytes()

    created_cat = repo_cat.create(state_cat, artifact_encoding="sealed")
    cat_path = repo_cat.manifest_path(created_cat["id"])
    descriptor = json.loads(cat_path.read_bytes())
    assert descriptor["$format"] == "trading-max-backup-catalog-v1"
    assert repo_cat.verify(created_cat["id"])["files"] == created_cat["files"]
    assert not backup_stalled(repo_cat.root, stalled_cat)

    bad_sha = ("0" if descriptor["sha256"][0] != "0" else "1") + descriptor["sha256"][1:]
    cat_path.write_text(json.dumps({**descriptor, "sha256": bad_sha}))
    with pytest.raises(ValueError, match="backup manifest catalog checksum mismatch"):
        repo_cat.read_manifest(created_cat["id"])
    with pytest.raises(ValueError, match="backup manifest catalog checksum mismatch"):
        repo_cat.verify(created_cat["id"])
    assert (repo_cat.root / "background-status.json").read_bytes() == original_cat_status
    assert backup_stalled(repo_cat.root, stalled_cat)

    cat_path.write_text(json.dumps({**descriptor, "bytes": descriptor["bytes"] - 1}))
    with pytest.raises(ValueError, match="backup manifest catalog checksum mismatch"):
        repo_cat.read_manifest(created_cat["id"])
    assert backup_stalled(repo_cat.root, stalled_cat)

    # 2. Large (> 2 MiB) plain manifest from create(physical): corrupting one mid-file byte
    # must fail the official reader and keep stalled.
    state_large = tmp_path / "state-large"
    example(state_large, extra=260)
    service_large = tmp_path / "service-large"
    service_large.mkdir()
    repo_large = BackupRepository(service_large / "backups/repository")
    stalled_large = stall_repo(repo_large, state_large, service_large)
    original_large_status = (repo_large.root / "background-status.json").read_bytes()

    nested = state_large / "deep" / ("segment-" + "a" * 60) / ("segment-" + "b" * 60)
    nested.mkdir(parents=True)
    for index in range(9_000):
        (nested / f"synthetic-fixture-entry-{index:05d}.txt").write_text("x")
    created_large = repo_large.create(state_large, artifact_encoding="physical")
    large_path = repo_large.manifest_path(created_large["id"])
    large_raw = large_path.read_bytes()
    assert len(large_raw) > 2 * 1024 * 1024
    assert repo_large.verify(created_large["id"])["files"] == created_large["files"]
    assert not backup_stalled(repo_large.root, stalled_large)

    corrupted = bytearray(large_raw)
    corrupted[len(corrupted) // 2] = 0x00
    large_path.write_bytes(bytes(corrupted))
    with pytest.raises(json.JSONDecodeError):
        repo_large.read_manifest(created_large["id"])
    with pytest.raises(json.JSONDecodeError):
        repo_large.verify(created_large["id"])
    assert (repo_large.root / "background-status.json").read_bytes() == original_large_status
    assert backup_stalled(repo_large.root, stalled_large)

    # Flipping one hex character in a single file digest keeps valid JSON and identical totals,
    # yet fails official repo.verify() and keeps stalled until the original bytes are restored.
    parsed_large = json.loads(large_raw)
    target_name = next(name for name in parsed_large["files"] if name.startswith("deep/"))
    original_sha = parsed_large["files"][target_name]["sha256"]
    flipped_sha = ("0" if original_sha[0] != "0" else "1") + original_sha[1:]
    flipped_raw = large_raw.replace(original_sha.encode("ascii"), flipped_sha.encode("ascii"), 1)
    assert len(flipped_raw) == len(large_raw) and flipped_raw != large_raw
    large_path.write_bytes(flipped_raw)
    with pytest.raises(FileNotFoundError):
        repo_large.verify(created_large["id"])
    assert (repo_large.root / "background-status.json").read_bytes() == original_large_status
    assert backup_stalled(repo_large.root, stalled_large)

    large_path.write_bytes(large_raw)
    assert repo_large.verify(created_large["id"])["files"] == created_large["files"]
    assert not backup_stalled(repo_large.root, stalled_large)


def test_bounded_backup_timestamps_never_overflow_in_scanner_or_stalled(tmp_path):
    from datetime import timezone

    from trading_max.backup_repository import parse_backup_id_utc, parse_bounded_utc
    from trading_max.physical_recovery import latest_verified_manifest

    assert parse_bounded_utc("1970-01-01T00:00:00+00:00") == datetime(1970, 1, 1, tzinfo=UTC)
    assert parse_bounded_utc("2999-12-31T23:59:59+00:00") == datetime(
        2999, 12, 31, 23, 59, 59, tzinfo=UTC
    )
    assert parse_backup_id_utc("19700101T000000Z-abcdef012345") == datetime(1970, 1, 1, tzinfo=UTC)

    for bad_ts in (
        "0001-01-01T00:00:00+00:00",
        "0001-01-01T00:00:00.000001+00:00",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59+00:00",
        "9999-12-31T23:59:59-01:00",
        "1969-12-31T23:59:59+00:00",
        "3000-01-01T00:00:00+00:00",
        "2026-12-03T12:00:00",
        "not-a-date",
        "",
        123,
    ):
        with pytest.raises(ValueError):
            parse_bounded_utc(bad_ts)

    for bad_id in (
        "00010101T000000Z-aaaa00000001",
        "00000101T000000Z-aaaa00000002",
        "99991231T235959Z-aaaa00000003",
        "20269999T999999Z-aaaa00000004",
        "../escape",
    ):
        with pytest.raises(ValueError):
            parse_backup_id_utc(bad_id)

    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    for bad_name in (
        "00010101T000000Z-aaaa00000001.json",
        "00000101T000000Z-aaaa00000002.json",
        "99991231T235959Z-aaaa00000003.json",
        "20269999T999999Z-aaaa00000004.json",
    ):
        (snapshots / bad_name).write_text("{}")

    assert latest_verified_manifest(tmp_path, since=datetime.min.replace(tzinfo=UTC)) is None
    assert (
        latest_verified_manifest(
            tmp_path, since=datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=1)))
        )
        is None
    )
    assert latest_verified_manifest(tmp_path, since=datetime.max.replace(tzinfo=UTC)) is None
    assert (
        latest_verified_manifest(tmp_path, since=datetime.fromisoformat("2026-12-03T12:00:00"))
        is None
    )
    assert latest_verified_manifest(tmp_path) is None

    for extreme in (
        "0001-01-01T00:00:00+00:00",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59+00:00",
        "9999-12-31T23:59:59-01:00",
    ):
        assert not backup_stalled(
            tmp_path,
            {
                "status": "deferred",
                "timeBudgetRuns": {"count": 2, "sinceCreatedAt": extreme},
            },
        )


def _register_synthetic_export(
    store,
    *,
    report_id: int,
    rows: str = "",
) -> Path:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    start = (now - timedelta(days=30)).date()
    end = now.date()
    export_csv = store.export_destination(report_id=report_id, start=start, end=end)
    export_csv.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Exchange rate,Total,Currency conversion fee,Currency (Total)\n" + rows,
        encoding="utf-8",
    )
    store.register_export(
        path=export_csv,
        environment="live",
        report={
            "reportId": report_id,
            "componentReportIds": [report_id],
            "status": "Finished",
            "timeFrom": (now - timedelta(days=30)).isoformat(),
            "timeTo": now.isoformat(),
            "dataIncluded": "synthetic",
        },
        account_summary={"id": 1001, "currency": "GBP"},
        reconciliation={"status": "verified"},
    )
    return export_csv


def _write_synthetic_trading212_state(state: Path, *, include_ledger: bool = True) -> Path:
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore

    store = ManagedAccountStore("isa", data_root=state / "trading212")
    if include_ledger:
        _register_synthetic_export(store, report_id=100)
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    store.save_pending(
        report_id=101,
        environment="live",
        time_from=now - timedelta(days=30),
        time_to=now,
    )
    return store.pending_path


def test_checkpoint_skips_vanished_pending_export_between_listing_and_copy(tmp_path, monkeypatch):
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, latest_export_path

    state = tmp_path / "state"
    run_id, _ = example(state)
    pending_path = _write_synthetic_trading212_state(state)
    original_included = checkpoints._included_files

    def list_then_delete_pending(root: Path):
        items = list(original_included(root))
        if pending_path.exists():
            pending_path.unlink()
        return iter(items)

    monkeypatch.setattr(checkpoints, "_included_files", list_then_delete_pending)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state, label="deployment")

    assert captured["snapshotRunId"] == run_id
    assert captured["skippedFiles"] == 1
    receipt = Path(captured["checkpoint"])
    metadata = json.loads(receipt.read_bytes())
    relative_pending = "trading212/isa/pending_export.json"
    expected_skipped = {relative_pending: {"reason": "source disappeared before copy"}}
    assert relative_pending not in metadata["files"]
    assert metadata["skippedFiles"] == expected_skipped
    assert "trading212/isa/latest_export.json" in metadata["files"]
    assert not (receipt.parent / "state" / relative_pending).exists()

    archived = physical.archive_checkpoint(repo, captured["id"])
    assert archived["archiveStatus"] == "verified"
    archived_receipt = json.loads(receipt.read_bytes())
    assert archived_receipt["archived"] is True
    assert archived_receipt["skippedFiles"] == expected_skipped
    assert physical.has_verified_terminal_receipt(repo.root, captured["id"])
    assert repo.verify(captured["id"])["snapshotRunId"] == run_id

    restored = tmp_path / "restored"
    repo.restore(captured["id"], restored)
    assert SnapshotStore(restored).latest().manifest.run_id == run_id
    assert (restored / "trading212/isa/latest_export.json").is_file()
    assert not (restored / relative_pending).exists()
    restored_export = latest_export_path("isa", data_root=restored / "trading212")
    assert restored_export is not None and restored_export.is_file()
    assert restored_export.name.endswith("_100.csv")
    restored_store = ManagedAccountStore("isa", data_root=restored / "trading212")
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    assert (
        restored_store.matching_pending(
            environment="live", time_from=now - timedelta(days=30), time_to=now
        )
        is None
    )


@pytest.mark.parametrize("mode", ["before_copy_fn", "after_copy_fn"])
def test_checkpoint_skips_pending_export_deleted_mid_copy(tmp_path, monkeypatch, mode):
    state = tmp_path / "state"
    run_id, _ = example(state)
    pending_path = _write_synthetic_trading212_state(state, include_ledger=False)
    original_copy = checkpoints.copy_independent

    def delete_during_copy(source: Path, target: Path) -> None:
        if source == pending_path:
            if mode == "before_copy_fn":
                source.unlink()
                original_copy(source, target)
            else:
                original_copy(source, target)
                source.unlink()
            return
        original_copy(source, target)

    monkeypatch.setattr(checkpoints, "copy_independent", delete_during_copy)
    repo = BackupRepository(tmp_path / "repository")
    captured = checkpoints.checkpoint(repo, state, label="deployment")

    assert captured["skippedFiles"] == 1
    receipt = Path(captured["checkpoint"])
    stage_tree = receipt.parent / "state"
    relative_pending = "trading212/isa/pending_export.json"
    expected_skipped = {relative_pending: {"reason": "source disappeared during copy"}}
    metadata = json.loads(receipt.read_bytes())
    assert relative_pending not in metadata["files"]
    assert metadata["skippedFiles"] == expected_skipped
    assert not (stage_tree / relative_pending).exists()
    assert not (stage_tree / "trading212").exists()

    archived = physical.archive_checkpoint(repo, captured["id"])
    assert archived["archiveStatus"] == "verified"
    assert json.loads(receipt.read_bytes())["skippedFiles"] == expected_skipped
    assert repo.verify(captured["id"])["snapshotRunId"] == run_id
    restored = tmp_path / "restored"
    repo.restore(captured["id"], restored)
    assert SnapshotStore(restored).latest().manifest.run_id == run_id
    assert not (restored / relative_pending).exists()


def test_checkpoint_aborts_when_non_transient_or_referenced_csv_vanishes(tmp_path, monkeypatch):
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, latest_export_path

    # 1. A vanished regular file keeps CheckpointSourceError retry semantics.
    state = tmp_path / "state"
    example(state, extra=2)
    vanished = state / "fixture-0.txt"
    original_included = checkpoints._included_files

    def list_then_delete_regular(root: Path):
        items = list(original_included(root))
        if vanished.exists():
            vanished.unlink()
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_delete_regular)
        repo = BackupRepository(tmp_path / "repository")
        with pytest.raises(checkpoints.CheckpointSourceError, match=r"fixture-0\.txt"):
            checkpoints.checkpoint(repo, state)
        assert pending(repo) == []

    # 2. A referenced broker CSV vanishing between listing and copy aborts capture.
    csv_state = tmp_path / "csv-state"
    example(csv_state)
    store = ManagedAccountStore("isa", data_root=csv_state / "trading212")
    export_100 = _register_synthetic_export(
        store,
        report_id=100,
        rows="Deposit,2026-12-01 10:00:00,,,,dep-100,,,,50.00,0.00,GBP\n",
    )

    def list_then_delete_csv(root: Path):
        items = list(original_included(root))
        if export_100.exists():
            export_100.unlink()
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_delete_csv)
        csv_repo = BackupRepository(tmp_path / "csv-repository")
        with pytest.raises(checkpoints.CheckpointSourceError, match="from_"):
            checkpoints.checkpoint(csv_repo, csv_state, label="deployment")
        assert pending(csv_repo) == []
        with pytest.raises(checkpoints.CheckpointSourceError):
            run_background(csv_repo, csv_state)
        assert pending(csv_repo) == []

    # 3. Even if CSV vanished before enumeration, staged latest_export.json verification rejects it.
    pre_broken_repo = BackupRepository(tmp_path / "pre-broken-repository")
    with pytest.raises(checkpoints.CheckpointSourceError, match="missing from checkpoint"):
        checkpoints.checkpoint(pre_broken_repo, csv_state, label="deployment")
    assert pending(pre_broken_repo) == []

    # 4. Background backup succeeds when only pending_export.json vanishes.
    bg_state = tmp_path / "bg-state"
    bg_run_id, _ = example(bg_state, extra=1)
    bg_pending = _write_synthetic_trading212_state(bg_state)

    def list_then_delete_bg_pending(root: Path):
        items = list(original_included(root))
        if bg_pending.exists():
            bg_pending.unlink()
        return iter(items)

    monkeypatch.setattr(checkpoints, "_included_files", list_then_delete_bg_pending)
    bg_repo = BackupRepository(tmp_path / "bg-repository")
    bg_result = run_background(bg_repo, bg_state)
    assert bg_result["status"] == "succeeded"
    assert bg_result.get("captureError") is None
    assert bg_repo.verify(bg_result["lastBackupId"])["snapshotRunId"] == bg_run_id
    bg_receipt = bg_repo.root / "checkpoints" / bg_result["lastBackupId"] / "checkpoint.json"
    assert json.loads(bg_receipt.read_bytes())["skippedFiles"] == {
        "trading212/isa/pending_export.json": {"reason": "source disappeared before copy"}
    }
    bg_restored = tmp_path / "bg-restored"
    bg_repo.restore(bg_result["lastBackupId"], bg_restored)
    assert latest_export_path("isa", data_root=bg_restored / "trading212") is not None


def test_checkpoint_pins_concurrently_completed_broker_export_and_restores_ledger(
    tmp_path, monkeypatch
):
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, latest_export_path

    # 1. Export completing after pointer staging/enumeration leaves the staged pointer
    # pinned to 100, records the vanished pending marker, and restores 100 cleanly.
    state = tmp_path / "state"
    run_id, _ = example(state)
    _write_synthetic_trading212_state(state)
    store = ManagedAccountStore("isa", data_root=state / "trading212")
    original_included = checkpoints._included_files
    completed = False

    def list_then_complete_export(root: Path):
        nonlocal completed
        items = list(original_included(root))
        if not completed:
            completed = True
            _register_synthetic_export(
                store,
                report_id=101,
                rows="Deposit,2026-12-03 10:00:00,,,,dep-101,,,,100.00,0.00,GBP\n",
            )
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_complete_export)
        repo = BackupRepository(tmp_path / "repository")
        captured = checkpoints.checkpoint(repo, state, label="deployment")

    expected_skipped = {
        "trading212/isa/pending_export.json": {"reason": "source disappeared before copy"}
    }
    assert captured["skippedFiles"] == 1
    assert json.loads(Path(captured["checkpoint"]).read_bytes())["skippedFiles"] == expected_skipped
    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"
    assert json.loads(Path(captured["checkpoint"]).read_bytes())["skippedFiles"] == expected_skipped
    assert repo.verify(captured["id"])["snapshotRunId"] == run_id

    restored = tmp_path / "restored"
    repo.restore(captured["id"], restored)
    restored_csv = latest_export_path("isa", data_root=restored / "trading212")
    assert restored_csv is not None and restored_csv.is_file()
    assert restored_csv.name.endswith("_100.csv")
    assert restored_csv.read_bytes() == (state / restored_csv.relative_to(restored)).read_bytes()

    # 2. Export completing after DB copy and before pointer staging stages 101 (matching
    # register-then-ingest order), enumerates 101's CSV, and keeps historical 100.csv too.
    early_state = tmp_path / "early-state"
    early_run_id, _ = example(early_state)
    _write_synthetic_trading212_state(early_state)
    early_store = ManagedAccountStore("isa", data_root=early_state / "trading212")
    early_100 = latest_export_path("isa", data_root=early_state / "trading212")
    assert early_100 is not None
    original_copy_db = checkpoints.copy_database
    early_completed = False

    def complete_export_after_db_copy(source: Path, target: Path, progress=None) -> None:
        nonlocal early_completed
        original_copy_db(source, target, progress)
        if not early_completed and source == early_state / "trading_max.db":
            early_completed = True
            _register_synthetic_export(
                early_store,
                report_id=101,
                rows="Deposit,2026-12-03 10:00:00,,,,dep-early-101,,,,150.00,0.00,GBP\n",
            )

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "copy_database", complete_export_after_db_copy)
        early_repo = BackupRepository(tmp_path / "early-repository")
        early_captured = checkpoints.checkpoint(early_repo, early_state, label="deployment")

    assert early_captured["skippedFiles"] == 0
    assert (
        physical.archive_checkpoint(early_repo, early_captured["id"])["archiveStatus"] == "verified"
    )
    assert early_repo.verify(early_captured["id"])["snapshotRunId"] == early_run_id
    early_restored = tmp_path / "early-restored"
    early_repo.restore(early_captured["id"], early_restored)
    early_csv = latest_export_path("isa", data_root=early_restored / "trading212")
    assert early_csv is not None and early_csv.name.endswith("_101.csv")
    assert "dep-early-101" in early_csv.read_text(encoding="utf-8")
    assert (
        early_csv.read_bytes() == (early_state / early_csv.relative_to(early_restored)).read_bytes()
    )
    restored_100 = early_restored / early_100.relative_to(early_state)
    assert restored_100.is_file() and restored_100.read_bytes() == early_100.read_bytes()

    # 3. Background path under the same races also publishes consistent, restorable ledgers.
    bg_state = tmp_path / "bg-state"
    example(bg_state)
    _write_synthetic_trading212_state(bg_state)
    bg_store = ManagedAccountStore("isa", data_root=bg_state / "trading212")
    bg_completed = False

    def list_then_complete_bg_export(root: Path):
        nonlocal bg_completed
        items = list(original_included(root))
        if not bg_completed:
            bg_completed = True
            _register_synthetic_export(
                bg_store,
                report_id=101,
                rows="Deposit,2026-12-03 10:00:00,,,,dep-bg-101,,,,200.00,0.00,GBP\n",
            )
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_complete_bg_export)
        bg_repo = BackupRepository(tmp_path / "bg-repository")
        bg_result = run_background(bg_repo, bg_state)
    assert bg_result["status"] == "succeeded"
    bg_receipt = bg_repo.root / "checkpoints" / bg_result["lastBackupId"] / "checkpoint.json"
    assert json.loads(bg_receipt.read_bytes())["skippedFiles"] == expected_skipped
    bg_restored = tmp_path / "bg-restored"
    bg_repo.restore(bg_result["lastBackupId"], bg_restored)
    bg_csv = latest_export_path("isa", data_root=bg_restored / "trading212")
    assert bg_csv is not None and bg_csv.name.endswith("_100.csv")
    assert bg_csv.read_bytes() == (bg_state / bg_csv.relative_to(bg_restored)).read_bytes()

    # 4. If the referenced CSV's bytes on disk mismatch latest_export.json's SHA-256, capture fails.
    source_csv = latest_export_path("isa", data_root=state / "trading212")
    assert source_csv is not None
    source_csv.write_text(
        source_csv.read_text(encoding="utf-8") + "corrupt,row\n", encoding="utf-8"
    )
    bad_repo = BackupRepository(tmp_path / "bad-repository")
    with pytest.raises(checkpoints.CheckpointSourceError, match=r"sha256|size mismatch"):
        checkpoints.checkpoint(bad_repo, state)
    assert pending(bad_repo) == []


def test_checkpoint_keeps_historical_csv_and_rejects_vanished_historical_after_concurrent_export(
    tmp_path, monkeypatch
):
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, latest_export_path

    # 1. Concurrent export 101 completes during inventory while historical 100 stays on disk:
    # 100 remains intact and readable via latest_export_path after restore.
    state = tmp_path / "state"
    run_id, _ = example(state)
    store = ManagedAccountStore("isa", data_root=state / "trading212")
    csv_100 = _register_synthetic_export(
        store,
        report_id=100,
        rows="Deposit,2026-12-01 10:00:00,,,,dep-hist-100,,,,50.00,0.00,GBP\n",
    )
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    store.save_pending(
        report_id=101,
        environment="live",
        time_from=now - timedelta(days=30),
        time_to=now,
    )
    original_included = checkpoints._included_files

    def finish_101_keeping_100(root: Path):
        items = list(original_included(root))
        _register_synthetic_export(
            store,
            report_id=101,
            rows="Deposit,2026-12-03 10:00:00,,,,dep-101,,,,100.00,0.00,GBP\n",
        )
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", finish_101_keeping_100)
        repo = BackupRepository(tmp_path / "repository")
        captured = checkpoints.checkpoint(repo, state, label="deployment")

    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"
    assert repo.verify(captured["id"])["snapshotRunId"] == run_id
    restored = tmp_path / "restored"
    repo.restore(captured["id"], restored)
    restored_csv = latest_export_path("isa", data_root=restored / "trading212")
    assert restored_csv is not None and restored_csv.name.endswith("_100.csv")
    assert "dep-hist-100" in restored_csv.read_text(encoding="utf-8")
    assert restored_csv.read_bytes() == csv_100.read_bytes()

    # 2. Second-round counterexample: if concurrent export 101 completes AND historical 100
    # vanishes after enumeration (or between pointer staging and enumeration), capture MUST
    # fail with CheckpointSourceError instead of dropping 100 and publishing.
    loss_state = tmp_path / "loss-state"
    example(loss_state)
    loss_store = ManagedAccountStore("isa", data_root=loss_state / "trading212")
    loss_100 = _register_synthetic_export(
        loss_store,
        report_id=100,
        rows="Deposit,2026-12-01 10:00:00,,,,dep-hist-100,,,,50.00,0.00,GBP\n",
    )
    loss_store.save_pending(
        report_id=101,
        environment="live",
        time_from=now - timedelta(days=30),
        time_to=now,
    )

    def finish_101_and_delete_100_after_listing(root: Path):
        items = list(original_included(root))
        _register_synthetic_export(
            loss_store,
            report_id=101,
            rows="Deposit,2026-12-03 10:00:00,,,,dep-101,,,,100.00,0.00,GBP\n",
        )
        loss_100.unlink()
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", finish_101_and_delete_100_after_listing)
        loss_repo = BackupRepository(tmp_path / "loss-repository")
        with pytest.raises(checkpoints.CheckpointSourceError):
            checkpoints.checkpoint(loss_repo, loss_state, label="deployment")
        assert pending(loss_repo) == []

    # Even when historical 100 vanished between pointer staging and enumeration, the final
    # staged pointer verification rejects the missing referenced CSV before publication.
    pre_loss_state = tmp_path / "pre-loss-state"
    example(pre_loss_state)
    pre_loss_store = ManagedAccountStore("isa", data_root=pre_loss_state / "trading212")
    pre_loss_100 = _register_synthetic_export(pre_loss_store, report_id=100)
    pre_loss_store.save_pending(
        report_id=101,
        environment="live",
        time_from=now - timedelta(days=30),
        time_to=now,
    )

    def finish_101_and_delete_100_before_listing(root: Path):
        _register_synthetic_export(pre_loss_store, report_id=101)
        pre_loss_100.unlink()
        return original_included(root)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", finish_101_and_delete_100_before_listing)
        pre_loss_repo = BackupRepository(tmp_path / "pre-loss-repository")
        with pytest.raises(checkpoints.CheckpointSourceError, match="missing from checkpoint"):
            checkpoints.checkpoint(pre_loss_repo, pre_loss_state, label="deployment")
        assert pending(pre_loss_repo) == []


def test_checkpoint_preserves_cross_account_shared_csv_with_concurrent_101_and_102(
    tmp_path, monkeypatch
):
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, latest_export_path

    def init_shared_state(root: Path):
        run_id, _ = example(root)
        isa = ManagedAccountStore("isa", data_root=root / "trading212")
        gia = ManagedAccountStore("gia", data_root=root / "trading212")
        shared_100 = _register_synthetic_export(
            isa,
            report_id=100,
            rows="Deposit,2026-12-01 10:00:00,,,,dep-shared-100,,,,40.00,0.00,GBP\n",
        )
        gia.register_export(
            path=shared_100,
            environment="live",
            report={"reportId": 100, "componentReportIds": [100], "status": "Finished"},
            account_summary={"id": 2001, "currency": "GBP"},
            reconciliation={"status": "verified"},
        )
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        isa.save_pending(
            report_id=101,
            environment="live",
            time_from=now - timedelta(days=30),
            time_to=now,
        )
        return run_id, isa, gia, shared_100

    # 1. Both ISA (101) and GIA (102) register new exports during inventory while shared 100
    # remains on disk: both staged pointers remain pinned to 100, and both accounts restore.
    state = tmp_path / "shared-state"
    run_id, isa, gia, shared_100 = init_shared_state(state)
    original_included = checkpoints._included_files

    def advance_both_after_listing(root: Path):
        items = list(original_included(root))
        _register_synthetic_export(
            isa,
            report_id=101,
            rows="Deposit,2026-12-03 10:00:00,,,,dep-isa-101,,,,10.00,0.00,GBP\n",
        )
        _register_synthetic_export(
            gia,
            report_id=102,
            rows="Deposit,2026-12-03 11:00:00,,,,dep-gia-102,,,,20.00,0.00,GBP\n",
        )
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", advance_both_after_listing)
        repo = BackupRepository(tmp_path / "shared-repository")
        captured = checkpoints.checkpoint(repo, state, label="deployment")

    expected_skipped = {
        "trading212/isa/pending_export.json": {"reason": "source disappeared before copy"}
    }
    assert json.loads(Path(captured["checkpoint"]).read_bytes())["skippedFiles"] == expected_skipped
    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"
    assert repo.verify(captured["id"])["snapshotRunId"] == run_id

    restored = tmp_path / "shared-restored"
    repo.restore(captured["id"], restored)
    for profile in ("isa", "gia"):
        restored_csv = latest_export_path(profile, data_root=restored / "trading212")
        assert restored_csv is not None and restored_csv.name.endswith("_100.csv")
        assert "dep-shared-100" in restored_csv.read_text(encoding="utf-8")
        assert restored_csv.read_bytes() == shared_100.read_bytes()

    # 2. If GIA registers 102 after DB copy and before pointer staging while ISA advances to 101
    # after listing, GIA restores 102 and ISA restores shared 100 cleanly.
    staggered_state = tmp_path / "staggered-state"
    staggered_run_id, staggered_isa, staggered_gia, staggered_100 = init_shared_state(
        staggered_state
    )
    original_copy_db = checkpoints.copy_database
    gia_registered = False

    def gia_102_after_db(source: Path, target: Path, progress=None) -> None:
        nonlocal gia_registered
        original_copy_db(source, target, progress)
        if not gia_registered and source == staggered_state / "trading_max.db":
            gia_registered = True
            _register_synthetic_export(
                staggered_gia,
                report_id=102,
                rows="Deposit,2026-12-03 11:00:00,,,,dep-staggered-102,,,,30.00,0.00,GBP\n",
            )

    def isa_101_after_listing(root: Path):
        items = list(original_included(root))
        _register_synthetic_export(
            staggered_isa,
            report_id=101,
            rows="Deposit,2026-12-03 10:00:00,,,,dep-staggered-101,,,,10.00,0.00,GBP\n",
        )
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "copy_database", gia_102_after_db)
        patch.setattr(checkpoints, "_included_files", isa_101_after_listing)
        staggered_repo = BackupRepository(tmp_path / "staggered-repository")
        staggered_captured = checkpoints.checkpoint(
            staggered_repo, staggered_state, label="deployment"
        )

    assert (
        physical.archive_checkpoint(staggered_repo, staggered_captured["id"])["archiveStatus"]
        == "verified"
    )
    assert staggered_repo.verify(staggered_captured["id"])["snapshotRunId"] == staggered_run_id
    staggered_restored = tmp_path / "staggered-restored"
    staggered_repo.restore(staggered_captured["id"], staggered_restored)
    restored_gia = latest_export_path("gia", data_root=staggered_restored / "trading212")
    restored_isa = latest_export_path("isa", data_root=staggered_restored / "trading212")
    assert restored_gia is not None and restored_gia.name.endswith("_102.csv")
    assert "dep-staggered-102" in restored_gia.read_text(encoding="utf-8")
    assert restored_isa is not None and restored_isa.name.endswith("_100.csv")
    assert restored_isa.read_bytes() == staggered_100.read_bytes()

    # 3. Round-2 counterexample: if both live pointers move (ISA->101, GIA->102) and the shared
    # unreferenced 100 CSV is removed from source before copy or before listing, capture aborts
    # with CheckpointSourceError and never publishes an inconsistent checkpoint or clears stalled.
    broken_state = tmp_path / "broken-shared-state"
    _, broken_isa, broken_gia, broken_100 = init_shared_state(broken_state)

    def advance_and_delete_shared_100(root: Path):
        items = list(original_included(root))
        _register_synthetic_export(broken_isa, report_id=101)
        _register_synthetic_export(broken_gia, report_id=102)
        broken_100.unlink()
        return iter(items)

    broken_repo = BackupRepository(tmp_path / "broken-shared-repository")
    status_path = broken_repo.root / "background-status.json"
    old_created = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    status_path.write_text(
        json.dumps(
            {
                "status": "deferred",
                "reason": "time-budget",
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": None,
                    "sinceBackupId": None,
                    "sinceCreatedAt": old_created,
                },
            }
        ),
        encoding="utf-8",
    )
    assert backup_stalled(broken_repo.root, json.loads(status_path.read_bytes()))
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", advance_and_delete_shared_100)
        with pytest.raises(checkpoints.CheckpointSourceError):
            checkpoints.checkpoint(broken_repo, broken_state, label="deployment")
        assert pending(broken_repo) == []
        assert backup_stalled(broken_repo.root, json.loads(status_path.read_bytes()))

    # Deleting shared 100 before enumeration is also caught by final cross-account verification.
    pre_broken_state = tmp_path / "pre-broken-shared-state"
    _, pre_isa, pre_gia, pre_100 = init_shared_state(pre_broken_state)

    def advance_and_delete_before_listing(root: Path):
        _register_synthetic_export(pre_isa, report_id=101)
        _register_synthetic_export(pre_gia, report_id=102)
        pre_100.unlink()
        return original_included(root)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", advance_and_delete_before_listing)
        pre_broken_repo = BackupRepository(tmp_path / "pre-broken-shared-repository")
        with pytest.raises(checkpoints.CheckpointSourceError, match="missing from checkpoint"):
            checkpoints.checkpoint(pre_broken_repo, pre_broken_state, label="deployment")
        assert pending(pre_broken_repo) == []


@pytest.mark.parametrize(
    ("target_errno", "race"),
    [
        (errno.ENOSPC, "none"),
        (errno.ENOSPC, "source-change"),
        (errno.ENOSPC, "vanished-marker-mid-copy"),
        (errno.ENOSPC, "vanished-marker-earlier"),
        (errno.EDQUOT, "source-change"),
        (errno.EROFS, "vanished-marker-mid-copy"),
    ],
)
def test_destination_enospc_propagates_and_fails_background_even_with_queued_checkpoint(
    tmp_path, monkeypatch, target_errno, race
):
    state = tmp_path / "state"
    example(state, extra=1)
    if race in {"vanished-marker-mid-copy", "vanished-marker-earlier"}:
        pending_path = _write_synthetic_trading212_state(state, include_ledger=False)
    else:
        pending_path = None
    repo = BackupRepository(tmp_path / "repository")
    older_queued = checkpoints.checkpoint(repo, state)
    receipt = Path(older_queued["checkpoint"])
    metadata = json.loads(receipt.read_bytes())
    metadata["createdAt"] = (datetime.now(UTC) - timedelta(days=4)).isoformat()
    receipt.write_text(json.dumps(metadata))

    if race == "vanished-marker-earlier":
        assert pending_path is not None
        original_included = checkpoints._included_files

        def list_then_delete_pending(root: Path):
            items = list(original_included(root))
            if pending_path.exists():
                pending_path.unlink()
            return iter(items)

        monkeypatch.setattr(checkpoints, "_included_files", list_then_delete_pending)

    original_copy = checkpoints.copy_independent

    def fail_target(source: Path, target: Path) -> None:
        if race == "vanished-marker-mid-copy":
            assert pending_path is not None
            if source == pending_path:
                source.unlink()
                raise OSError(target_errno, os.strerror(target_errno))
        elif source == state / "fixture-0.txt":
            if race == "source-change":
                source.write_text("concurrently changed during target failure", encoding="utf-8")
            if target_errno != errno.EROFS:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target.write_bytes(b"partial")
            raise OSError(target_errno, os.strerror(target_errno))
        original_copy(source, target)

    monkeypatch.setattr(checkpoints, "copy_independent", fail_target)
    with pytest.raises(OSError) as cp_exc:
        checkpoints.checkpoint(repo, state)
    assert cp_exc.value.errno == target_errno
    assert not isinstance(cp_exc.value, checkpoints.CheckpointSourceError)
    assert pending(repo) == [older_queued["id"]]

    if race in {"vanished-marker-mid-copy", "vanished-marker-earlier"}:
        assert pending_path is not None
        pending_path.parent.mkdir(parents=True, exist_ok=True)
        pending_path.write_text('{"report_id": 101}', encoding="utf-8")

    with pytest.raises(OSError) as bg_exc:
        run_background(repo, state)
    assert bg_exc.value.errno == target_errno
    status = json.loads((repo.root / "background-status.json").read_bytes())
    assert status["status"] == "failed"
    assert status.get("lastBackupId") is None
    assert status.get("captureError") is None
    assert "OSError" in status["error"]
    assert os.strerror(target_errno) in status["lastError"]
    assert pending(repo) == [older_queued["id"]]
    assert list(repo.snapshots.iterdir()) == []


@pytest.mark.parametrize(
    "scenario",
    [
        "dangling-pending-parent",
        "dangling-regular-parent",
        "live-parent-symlink",
        "dangling-mid-copy",
        "live-mid-copy",
        "dangling-broker-pointer-parent",
        "symlink-broker-pointer",
    ],
)
def test_checkpoint_rejects_dangling_and_live_ancestor_symlinks(tmp_path, monkeypatch, scenario):
    state = tmp_path / "state"
    example(state)
    if scenario in {
        "dangling-pending-parent",
        "dangling-mid-copy",
        "dangling-broker-pointer-parent",
        "symlink-broker-pointer",
    }:
        target_file = _write_synthetic_trading212_state(
            state,
            include_ledger=scenario in {"dangling-broker-pointer-parent", "symlink-broker-pointer"},
        )
        parent_dir = target_file.parent
    else:
        target_file = state / "nested/dir/data.txt"
        target_file.parent.mkdir(parents=True)
        target_file.write_text("synthetic-nested", encoding="utf-8")
        parent_dir = target_file.parent

    outside = tmp_path / "outside"
    if scenario in {"live-parent-symlink", "live-mid-copy"}:
        outside.mkdir()
        (outside / target_file.name).write_text("synthetic-outside", encoding="utf-8")

    repo = BackupRepository(tmp_path / "repository")
    if scenario == "dangling-broker-pointer-parent":
        shutil.rmtree(parent_dir)
        parent_dir.symlink_to(tmp_path / "missing-ancestor")
    elif scenario == "symlink-broker-pointer":
        pointer = parent_dir / "latest_export.json"
        pointer.unlink()
        pointer.symlink_to(tmp_path / "missing-pointer")
    elif scenario in {"dangling-mid-copy", "live-mid-copy"}:
        original_copy = checkpoints.copy_independent

        def swap_parent_mid_copy(source: Path, target: Path) -> None:
            if source == target_file:
                shutil.rmtree(parent_dir)
                if scenario == "live-mid-copy":
                    parent_dir.symlink_to(outside)
                else:
                    parent_dir.symlink_to(tmp_path / "missing-ancestor")
            original_copy(source, target)

        monkeypatch.setattr(checkpoints, "copy_independent", swap_parent_mid_copy)
    else:
        original_included = checkpoints._included_files

        def swap_parent_after_listing(root: Path):
            items = list(original_included(root))
            shutil.rmtree(parent_dir)
            if scenario == "live-parent-symlink":
                parent_dir.symlink_to(outside)
            else:
                parent_dir.symlink_to(tmp_path / "missing-ancestor")
            return iter(items)

        monkeypatch.setattr(checkpoints, "_included_files", swap_parent_after_listing)

    with pytest.raises(ValueError, match="symlink"):
        checkpoints.checkpoint(repo, state)
    assert pending(repo) == []


def test_archived_checkpoint_receipt_preserves_skipped_files_and_accepts_legacy_receipts(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    example(state)
    pending_path = _write_synthetic_trading212_state(state)
    original_included = checkpoints._included_files

    def list_then_delete_pending(root: Path):
        items = list(original_included(root))
        if pending_path.exists():
            pending_path.unlink()
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_delete_pending)
        repo = BackupRepository(tmp_path / "repository")
        captured = checkpoints.checkpoint(repo, state, label="deployment")

    receipt = Path(captured["checkpoint"])
    expected_skipped = {
        "trading212/isa/pending_export.json": {"reason": "source disappeared before copy"}
    }
    assert json.loads(receipt.read_bytes())["skippedFiles"] == expected_skipped

    # Reconciling after an interruption between manifest publication and archive receipt write
    # must also retain skippedFiles in the archived receipt.
    write = physical.atomic_json

    def interrupt_receipt(path: Path, data: dict) -> None:
        if path == receipt:
            raise InterruptedError("synthetic interruption after manifest publish")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "atomic_json", interrupt_receipt)
        with pytest.raises(InterruptedError):
            physical.archive_checkpoint(repo, captured["id"])

    assert physical.archive_checkpoint(repo, captured["id"])["archiveStatus"] == "verified"
    archived_payload = json.loads(receipt.read_bytes())
    assert archived_payload["archived"] is True
    assert archived_payload["skippedFiles"] == expected_skipped
    assert (
        physical.read_checkpoint_metadata(receipt, captured["id"])["skippedFiles"]
        == expected_skipped
    )
    assert "skippedFiles" not in repo.read_manifest(captured["id"])

    # Legacy archived receipts without skippedFiles remain valid and default empty.
    legacy_archived = dict(archived_payload)
    del legacy_archived["skippedFiles"]
    receipt.write_text(json.dumps(legacy_archived))
    assert physical.has_verified_terminal_receipt(repo.root, captured["id"])
    assert physical.read_checkpoint_metadata(receipt, captured["id"])["skippedFiles"] == {}

    # Legacy unarchived checkpoint receipts without skippedFiles archive cleanly with empty dict.
    legacy_captured = checkpoints.checkpoint(repo, state)
    legacy_receipt = Path(legacy_captured["checkpoint"])
    legacy_unarchived = json.loads(legacy_receipt.read_bytes())
    del legacy_unarchived["skippedFiles"]
    legacy_receipt.write_text(json.dumps(legacy_unarchived))
    assert physical.archive_checkpoint(repo, legacy_captured["id"])["archiveStatus"] == "verified"
    assert json.loads(legacy_receipt.read_bytes())["skippedFiles"] == {}

    # Malformed skippedFiles on an archived receipt is rejected.
    bad_archived = dict(archived_payload, skippedFiles="invalid")
    receipt.write_text(json.dumps(bad_archived))
    assert not physical.has_verified_terminal_receipt(repo.root, captured["id"])


def test_checkpoint_keeps_changed_file_error_and_database_disappearance_hard_errors(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    example(state, packed=True, extra=1)
    repo = BackupRepository(tmp_path / "repository")

    # 1. File modified while still existing keeps retryable CheckpointSourceError.
    original_copy = checkpoints.copy_independent

    def modify_during_copy(source: Path, target: Path) -> None:
        original_copy(source, target)
        if source == state / "fixture-0.txt":
            source.write_text("modified while still present")

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "copy_independent", modify_during_copy)
        with pytest.raises(checkpoints.CheckpointSourceError, match="changed during checkpoint"):
            checkpoints.checkpoint(repo, state)

    # 2. Main database disappearing before copy_database stays a hard error.
    original_copy_db = checkpoints.copy_database

    def delete_main_db(source: Path, target: Path, progress=None) -> None:
        if source == state / "trading_max.db":
            source.unlink()
        original_copy_db(source, target, progress)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "copy_database", delete_main_db)
        with pytest.raises(checkpoints.CheckpointSourceError, match="database disappeared"):
            checkpoints.checkpoint(repo, state)

    # 3. Object-pack index disappearing before copy_database stays a hard error.
    state_packed = tmp_path / "state-packed"
    example(state_packed, packed=True)
    index_path = state_packed / "artifacts/object-packs/index.sqlite3"

    def delete_index_db(source: Path, target: Path, progress=None) -> None:
        if source == index_path:
            source.unlink()
        original_copy_db(source, target, progress)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "copy_database", delete_index_db)
        with pytest.raises(checkpoints.CheckpointSourceError, match="database disappeared"):
            checkpoints.checkpoint(repo, state_packed)

    # 4. A dangling symlink placed after listing must raise ValueError, never skip.
    state_sym = tmp_path / "state-sym"
    example(state_sym, extra=1)
    target_file = state_sym / "fixture-0.txt"
    original_included = checkpoints._included_files

    def swap_with_dangling_symlink(root: Path):
        items = list(original_included(root))
        target_file.unlink()
        target_file.symlink_to(tmp_path / "missing-target")
        return iter(items)

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", swap_with_dangling_symlink)
        with pytest.raises(ValueError, match="symlink"):
            checkpoints.checkpoint(repo, state_sym)


def test_background_unexpected_exception_writes_status_record(tmp_path, monkeypatch):
    from trading_max import background_backup

    # 1. Unexpected exception during archival writes failed status with class + message.
    state = tmp_path / "state"
    example(state)
    repo = BackupRepository(tmp_path / "repository")

    def boom_archive(*args, **kwargs):
        raise RuntimeError("synthetic archival failure")

    with monkeypatch.context() as patch:
        patch.setattr(background_backup, "archive_checkpoint", boom_archive)
        with pytest.raises(RuntimeError, match="synthetic archival failure"):
            run_background(repo, state)
    status = json.loads((repo.root / "background-status.json").read_bytes())
    assert status["status"] == "failed"
    assert status["error"] == "RuntimeError: synthetic archival failure"
    assert status["lastError"] == "RuntimeError: synthetic archival failure"

    # 2. Unexpected exception before the archival loop (e.g., scanning queue) also writes status.
    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(LookupError("synthetic queue scan bug")),
        )
        with pytest.raises(LookupError, match="synthetic queue scan bug"):
            run_background(repo, state, force=True)
    pre_loop_status = json.loads((repo.root / "background-status.json").read_bytes())
    assert pre_loop_status["status"] == "failed"
    assert pre_loop_status["error"] == "LookupError: synthetic queue scan bug"
    assert pre_loop_status["lastError"] == "LookupError: synthetic queue scan bug"

    # 3. Unexpected exception inside maintain() writes failed status.
    with pytest.raises(KeyError, match="synthetic-maintenance-key"):
        run_background(
            repo,
            state,
            force=True,
            maintain=lambda _: (_ for _ in ()).throw(KeyError("synthetic-maintenance-key")),
        )
    maintain_status = json.loads((repo.root / "background-status.json").read_bytes())
    assert maintain_status["status"] == "failed"
    assert "KeyError" in maintain_status["error"]
    assert "synthetic-maintenance-key" in maintain_status["error"]
    assert maintain_status["lastError"] == maintain_status["error"]


def test_background_status_read_failure_preserves_prior_status_and_write_failure_keeps_exc(
    tmp_path, monkeypatch
):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=140)
    repo = BackupRepository(tmp_path / "repository")
    baseline = run_background(repo, state)
    assert baseline["status"] == "succeeded"

    # Seed budgetDeferral / timeBudgetRuns alongside lastBackup on disk.
    captured = checkpoints.checkpoint(repo, state)
    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def exceed_once(details):
        if details["phase"] == "verifying-physical-bytes":
            clock[0] += 1801.0

    repo.progress = exceed_once
    deferred = run_background(repo, state, max_seconds=1800)
    assert deferred["status"] == "deferred"
    assert deferred["reason"] == "time-budget"
    repo.progress = None
    monkeypatch.undo()

    status_path = repo.root / "background-status.json"
    prior_bytes = status_path.read_bytes()
    prior_status = json.loads(prior_bytes)
    assert prior_status["lastBackupId"] == baseline["lastBackupId"]
    assert prior_status["budgetDeferral"]["checkpointId"] == captured["id"]
    assert prior_status["timeBudgetRuns"]["count"] == 1

    # (c) Initialization read failure (EIO, ValueError, TimeoutError) must never overwrite the
    # persisted status file from an empty dict.
    for failure in (
        OSError(errno.EIO, os.strerror(errno.EIO)),
        ValueError("corrupt status json"),
        TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT)),
    ):
        status_out: dict = {}
        with monkeypatch.context() as patch:
            patch.setattr(
                background_backup,
                "read_background_status",
                lambda *args, exc=failure, **kwargs: (_ for _ in ()).throw(exc),
            )
            with pytest.raises(type(failure)) as exc_info:
                run_background(repo, state, run_id="init-read-fail-run", status_out=status_out)
            assert exc_info.value is failure
        assert status_path.read_bytes() == prior_bytes
        assert status_out["runId"] == "init-read-fail-run"
        assert status_out["status"] == "failed"

    # Recovery after transient read fault completes cleanly.
    recovered = run_background(repo, state)
    assert recovered["status"] == "succeeded"
    assert recovered["runId"]
    assert recovered["runId"] != baseline["runId"]
    assert recovered["lastBackupId"] == captured["id"]

    # (a) Failure while writing background-status.json must not replace RuntimeError or
    # KeyboardInterrupt.
    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic queue scan fault")
            ),
        )
        patch.setattr(
            background_backup,
            "atomic_json",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            ),
        )
        with pytest.raises(RuntimeError, match="synthetic queue scan fault") as rt_exc:
            run_background(repo, state, force=True)
    assert any("statusWriteError" in note and "OSError" in note for note in rt_exc.value.__notes__)

    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt("stop now")),
        )
        patch.setattr(
            background_backup,
            "atomic_json",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            ),
        )
        with pytest.raises(KeyboardInterrupt, match="stop now") as ki_exc:
            run_background(repo, state, force=True)
    assert any("statusWriteError" in note and "OSError" in note for note in ki_exc.value.__notes__)


def test_background_deferral_write_failure_preserves_deferral_result(tmp_path, monkeypatch):
    from trading_max import background_backup

    state = tmp_path / "state"
    example(state, extra=260)
    service = tmp_path / "service"
    service.mkdir()
    repo = BackupRepository(service / "backups/repository")
    baseline = run_background(repo, state, service=service, max_seconds=1800)
    assert baseline["status"] == "succeeded"

    status_path = repo.root / "background-status.json"
    real_atomic_json = background_backup.atomic_json

    def fail_deferred_write(path, value):
        if path == status_path and value.get("status") == "deferred":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_atomic_json(path, value)

    # 1. deployment-active deferral when writing deferred status hits ENOSPC.
    prior_bytes = status_path.read_bytes()
    with (
        exclusive_lock(service / ".deployment.lock"),
        monkeypatch.context() as patch,
    ):
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        active = run_background(repo, state, service=service, max_seconds=1800)
    assert active["status"] == "deferred"
    assert active["reason"] == "deployment-active"
    assert "OSError" in active["statusWriteError"]
    assert status_path.read_bytes() == prior_bytes

    # 2. Cooperative deployment yield (InterruptedError) preserves deferred/interrupted.
    captured = checkpoints.checkpoint(repo, state)
    request = service / ".deployment-request-enospc.json"

    def yield_on_verify(details):
        if details["phase"] == "verifying-physical-bytes":
            request.write_text(json.dumps({"pid": os.getpid()}))

    repo.progress = yield_on_verify
    with monkeypatch.context() as patch:
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        yielded = run_background(repo, state, service=service, max_seconds=1800)
    request.unlink()
    repo.progress = None
    assert yielded["status"] == "deferred"
    assert yielded["reason"] == "interrupted"
    assert "yielded to deployment" in yielded["error"]
    assert yielded["lastError"] == yielded["error"]
    assert "OSError" in yielded["statusWriteError"]
    assert pending(repo) == [captured["id"]]

    # 3. Upstream I/O TimeoutError preserves deferred/timeout.
    staging = Path(captured["checkpoint"]).parent / "state"
    real_digest = physical.digest_file

    def raise_etimedout(path):
        if path.is_relative_to(staging):
            raise TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
        return real_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", raise_etimedout)
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        timed_out = run_background(repo, state, service=service, max_seconds=1800)
    assert timed_out["status"] == "deferred"
    assert timed_out["reason"] == "timeout"
    assert os.strerror(errno.ETIMEDOUT) in timed_out["error"]
    assert timed_out["lastError"] == timed_out["error"]
    assert "OSError" in timed_out["statusWriteError"]
    assert pending(repo) == [captured["id"]]

    # 4. Adaptive time-budget exhaustion preserves deferred/time-budget.
    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def exceed_budget(details):
        if details["phase"] == "verifying-physical-bytes":
            clock[0] += 1801.0

    repo.progress = exceed_budget
    with monkeypatch.context() as patch:
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        budget_deferred = run_background(repo, state, service=service, max_seconds=1800)
    repo.progress = None
    monkeypatch.undo()
    assert budget_deferred["status"] == "deferred"
    assert budget_deferred["reason"] == "time-budget"
    assert budget_deferred["error"] == background_backup.TIME_BUDGET_ERROR
    assert budget_deferred["lastError"] == background_backup.TIME_BUDGET_ERROR
    assert budget_deferred["budgetDeferral"]["checkpointId"] == captured["id"]
    assert budget_deferred["timeBudgetRuns"]["count"] == 1
    assert "OSError" in budget_deferred["statusWriteError"]
    assert pending(repo) == [captured["id"]]

    # 5. End-of-loop retryingCheckpoints deferral preserves deferred status.
    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "archive_checkpoint",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                physical.CheckpointReceiptError("transient receipt read lock")
            ),
        )
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        retrying = run_background(repo, state, service=service, max_seconds=1800)
    assert retrying["status"] == "deferred"
    assert captured["id"] in retrying["retryingCheckpoints"]
    assert "transient receipt read lock" in retrying["error"]
    assert "OSError" in retrying["statusWriteError"]
    assert pending(repo) == [captured["id"]]
