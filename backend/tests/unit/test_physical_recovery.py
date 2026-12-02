from __future__ import annotations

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
from trading_max.background_backup import pending, run_background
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
