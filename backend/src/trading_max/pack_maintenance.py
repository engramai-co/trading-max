"""Bounded conversion of verified loose records into immutable object packs.

The operator/managed wrapper holds the deployment and backup-repository locks
and validates independent recovery and all retained readers before entry.
Financial record retention is unchanged; this only retires exact duplicates.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .backup_repository import BackupRepository, atomic_json, read_verified_manifest_record
from .infrastructure import ContentAddressedArtifactStore, SnapshotStore, compressed_json
from .infrastructure.durable_files import atomic_bytes, sync_directory
from .infrastructure.manifest_catalog import FORMAT as CATALOG_FORMAT
from .infrastructure.object_packs import MAX_BYTES, ObjectPacks, stamp

_DIGEST = re.compile(r"[0-9a-f]{64}")
POLICY = "object-pack-policy.json"
HOT_BYTES = 256 * 1024
COLD_BYTES = 8 * 1024 * 1024
NIGHTLY_FILES = 65_536
NIGHTLY_BYTES = 2 * 1024 * 1024 * 1024
NIGHTLY_SECONDS = 120


class PackWindow:
    """Yield only between complete, verified and durably retired packs."""

    def __init__(self, seconds: float, *, should_yield=None, progress=None):
        if seconds <= 0:
            raise ValueError("packing time budget must be positive")
        self.started = time.monotonic()
        self.deadline = self.started + seconds
        self.should_yield = should_yield
        self.progress = progress
        self.reason: str | None = None

    def stopped(self) -> bool:
        if self.reason is None:
            if self.should_yield and self.should_yield():
                self.reason = "deployment-request"
            elif time.monotonic() >= self.deadline:
                self.reason = "time-budget"
        return self.reason is not None

    def report(self, **details) -> None:
        if self.progress:
            self.progress(details)


def enabled(root: Path) -> bool:
    path = root / POLICY
    if not path.exists():
        return False
    if path.is_symlink():
        raise ValueError("pack policy must not be a symlink")
    return json.loads(path.read_text()) == {"schemaVersion": 1, "enabled": True}


def enable(root: Path) -> None:
    atomic_json(root / POLICY, {"schemaVersion": 1, "enabled": True})


def _read(path: Path, encoding: str) -> tuple[bytes, str]:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("packing must not follow symlinks")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("loose packed source exceeds size limit")
    physical = path.read_bytes()
    digest = hashlib.sha256(physical).hexdigest()
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(physical)) as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != path.stem:
            raise ValueError("loose packed source checksum mismatch or size limit")
    elif encoding == "json":
        metadata = compressed_json.header(physical)
        if metadata and metadata[0] > MAX_BYTES:
            raise ValueError("decoded packed source exceeds size limit")
        raw = compressed_json.decode(physical)
    elif encoding in {"raw", "recovery-raw"}:
        raw = physical
        if encoding == "recovery-raw" and digest != path.name:
            raise ValueError("raw recovery source checksum mismatch")
    else:
        raise ValueError("unsupported loose record encoding")
    return raw, digest


class LoosePacker:
    def __init__(self, root: Path, packs: ObjectPacks, journals: Path):
        self.root = root.resolve(strict=True)
        self.packs = packs
        self.journals = journals.absolute()
        if self.journals.is_symlink():
            raise ValueError("pack journals must not be symlinks")
        self.journals.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, relative: str) -> Path:
        path = self.root / relative
        if path.resolve() != path or not path.is_relative_to(self.root) or path == self.root:
            raise ValueError("pack journal path escapes source root")
        return path

    def _finish(self, path: Path, journal: dict) -> None:
        journal["status"] = "complete"
        atomic_json(path, journal)
        archive = path.with_suffix(".json.gz")
        atomic_bytes(archive, gzip.compress(path.read_bytes(), compresslevel=9, mtime=0))
        if gzip.decompress(archive.read_bytes()) != path.read_bytes():
            raise ValueError("pack journal compression failed")
        path.unlink()
        sync_directory(path.parent)

    def recover(self) -> None:
        self.packs.recover_pending()
        for path in sorted(self.journals.glob("pack-*.json")):
            journal = json.loads(path.read_text())
            if journal.get("root") != str(self.root) or journal.get("pool") != str(self.packs.root):
                raise ValueError("pack journal belongs to another store")
            for item in journal["items"]:
                source = self._path(item["path"])
                present = self.packs.contains(item["key"])
                if not present:
                    if (
                        not source.is_file()
                        or hashlib.sha256(source.read_bytes()).hexdigest() != item["physicalSha256"]
                    ):
                        raise ValueError("interrupted pack lost its original source")
                    continue  # Not committed: preserve original and retry in a new batch.
                raw = self.packs.read(item["key"])
                if (
                    len(raw) != item["logicalBytes"]
                    or hashlib.sha256(raw).hexdigest() != item["logicalSha256"]
                ):
                    raise ValueError("interrupted pack failed recovery checksum")
                if source.exists():
                    if hashlib.sha256(source.read_bytes()).hexdigest() != item["physicalSha256"]:
                        raise ValueError("interrupted pack source changed; preserved")
                    source.unlink()
                    sync_directory(source.parent)
            self._finish(path, journal)

    def run(
        self,
        candidates,
        *,
        target_bytes=HOT_BYTES,
        max_files=4096,
        max_bytes=256 * 1024 * 1024,
        window: PackWindow | None = None,
    ) -> dict:
        if not 0 < target_bytes <= MAX_BYTES or min(max_files, max_bytes) <= 0:
            raise ValueError("packing budgets must be positive and bounded")
        self.recover()
        count = retired = consumed = sealed = 0
        pending = {}
        items = []
        pending_bytes = 0

        def flush():
            nonlocal count, retired, sealed, pending, pending_bytes, items
            if not pending:
                return
            journal_path = self.journals / ("pack-" + uuid.uuid4().hex + ".json")
            journal = {
                "schemaVersion": 1,
                "root": str(self.root),
                "pool": str(self.packs.root),
                "status": "prepared",
                "startedAt": datetime.now(UTC).isoformat(),
                "items": items,
            }
            atomic_json(journal_path, journal)
            result = self.packs.add(pending)
            # Read back the committed representation before retiring any aliases.
            for item in items:
                if self.packs.read(item["key"]) != pending[item["key"]]:
                    raise ValueError("packed record comparison failed; original preserved")
            touched = set()
            for item in items:
                source = self._path(item["path"])
                if (
                    list(stamp(source)) != item["stamp"]
                    or hashlib.sha256(source.read_bytes()).hexdigest() != item["physicalSha256"]
                ):
                    raise ValueError("loose source changed; packing stopped")
                source.unlink()
                touched.add(source.parent)
                count += 1
                retired += item["physicalBytes"]
            for directory in touched:
                sync_directory(directory)
            sealed += result["bytes"]
            self._finish(journal_path, journal)
            pending, items, pending_bytes = {}, [], 0
            if window:
                window.report(
                    convertedFiles=count, retiredFileBytes=retired, sealedFileBytes=sealed
                )

        for path, key, encoding in candidates:
            if not pending and window and window.stopped():
                break
            if not path.exists() and self.packs.contains(key):
                self.packs.read(key)  # A resumed journal already retired this alias.
                continue
            if count + len(items) >= max_files:
                if window:
                    window.reason = "item-budget"
                break
            relative = path.relative_to(self.root).as_posix()
            self._path(relative)
            before = stamp(path)
            raw, physical_digest = _read(path, encoding)
            if consumed + len(raw) > max_bytes:
                if window:
                    window.reason = "byte-budget"
                break
            if pending and (pending_bytes + len(raw) > target_bytes or len(items) >= 4096):
                flush()
                if window and window.stopped():
                    break  # The next original has only been read; leave it intact.
            if stamp(path) != before:
                raise ValueError("loose source changed while reading; preserved")
            items.append(
                {
                    "path": relative,
                    "key": key,
                    "stamp": list(before),
                    "physicalBytes": before[2],
                    "physicalSha256": physical_digest,
                    "logicalBytes": len(raw),
                    "logicalSha256": hashlib.sha256(raw).hexdigest(),
                }
            )
            pending[key] = raw
            pending_bytes += len(raw)
            consumed += len(raw)
        flush()
        return {
            "convertedFiles": count,
            "logicalBytes": consumed,
            "retiredFileBytes": retired,
            "sealedFileBytes": sealed,
        }


def artifact_candidates(root: Path):
    for family, prefix in [("json-chunks", "json"), ("history-chunks", "history")]:
        for path in sorted((root / family).glob("*/*.gz")):
            if _DIGEST.fullmatch(path.stem):
                yield path, prefix + "/" + path.stem, "gzip"
    for path in sorted((root / "sha256").glob("*")):
        if _DIGEST.fullmatch(path.name) and not path.with_name(path.name + ".meta.json").exists():
            yield path, "artifact/" + path.name, "json"


def pack_state(state: Path, journals: Path, **budgets) -> dict:
    cutoff = time.time_ns()
    store = ContentAddressedArtifactStore(state / "artifacts")
    snapshot = SnapshotStore(state, artifacts=store).latest(verify_artifacts=False)
    hot = set()
    # The published view reads these outputs and their physical blocks. Source
    # ancestry is retained evidence, not a reason to re-read every prior value
    # or classify the whole historical graph as an interactive working set.
    for ref in snapshot.manifest.artifacts if snapshot else []:
        artifact_id = ref.artifact_id
        hot.add("artifact/" + artifact_id)
        if store.path_for(artifact_id).with_name(artifact_id + ".meta.json").exists():
            continue
        descriptor = store.descriptor(artifact_id)
        if descriptor:
            for path in store.logical_paths(descriptor):
                prefix = "json" if path.parent.parent.name == "json-chunks" else "history"
                hot.add(prefix + "/" + path.stem)
    # Leave newly published loose records for the next cycle so classification
    # is tied to the pinned snapshot, not a changing latest pointer.
    candidates = [c for c in artifact_candidates(store.root) if c[0].stat().st_mtime_ns <= cutoff]
    cold = LoosePacker(store.root, store.packs, journals / "cold").run(
        (c for c in candidates if c[1] not in hot), target_bytes=COLD_BYTES, **budgets
    )
    remaining_files = budgets.get("max_files", 4096) - cold["convertedFiles"]
    remaining_bytes = budgets.get("max_bytes", 256 * 1024 * 1024) - cold["logicalBytes"]
    if remaining_files > 0 and remaining_bytes > 0:
        warm = LoosePacker(store.root, store.packs, journals / "hot").run(
            (c for c in candidates if c[1] in hot and c[0].exists()),
            target_bytes=HOT_BYTES,
            max_files=remaining_files,
            max_bytes=remaining_bytes,
            window=budgets.get("window"),
        )
        return {key: cold[key] + warm[key] for key in cold}
    return cold


def packable_blobs(repository):
    for path in sorted(repository.blobs.glob("*/*.gz")):
        if not _DIGEST.fullmatch(path.stem):
            continue
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("backup blob must not be a symlink")
        # Gzip's trailer is only a conservative skip hint, never proof of
        # integrity. Admitted records still undergo bounded decode + SHA checks;
        # large streamed files remain independently verified gzip objects.
        with path.open("rb") as handle:
            if path.stat().st_size >= 4:
                handle.seek(-4, 2)
                if int.from_bytes(handle.read(4), "little") > MAX_BYTES:
                    continue
        yield path


def pack_repository(repository: BackupRepository, journals: Path, **budgets) -> dict:
    """Caller holds repository lock; retain all original restore identities."""
    store = repository.packed_store
    store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    result = LoosePacker(store.root, store.packs, journals / "chunks").run(
        artifact_candidates(store.root), target_bytes=COLD_BYTES, **budgets
    )

    def candidates():
        for path in sorted(repository.root.glob("packed/*.json")):
            if _DIGEST.fullmatch(path.stem):
                yield path, "descriptor/" + path.stem, "raw"
        for path in packable_blobs(repository):
            yield path, "blob/" + path.stem, "gzip"

    remaining_files = budgets.get("max_files", 4096) - result["convertedFiles"]
    remaining_bytes = budgets.get("max_bytes", 256 * 1024 * 1024) - result["logicalBytes"]
    if remaining_files > 0 and remaining_bytes > 0:
        other = LoosePacker(repository.root, repository.packs, journals / "blobs").run(
            candidates(),
            target_bytes=COLD_BYTES,
            max_files=remaining_files,
            max_bytes=remaining_bytes,
            window=budgets.get("window"),
        )
        result = {key: result[key] + other[key] for key in result}
    return result


def compact_manifests(repository: BackupRepository, *, max_files=64) -> dict:
    """Replace only manifests that round-trip exactly; keep their original dates."""
    count = original = after = 0
    for path in sorted(repository.snapshots.glob("*.json")):
        if count >= max_files:
            break
        raw = path.read_bytes()
        if json.loads(raw).get("$format") == CATALOG_FORMAT:
            continue
        before = stamp(path)
        prior_record = read_verified_manifest_record(repository.root, path.stem, manifest_bytes=raw)
        descriptor = repository.manifest_catalog.encode(raw, path.stem)
        if stamp(path) != before:
            raise ValueError("backup manifest changed during cataloging")
        published = json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()
        atomic_bytes(path, published)
        os.utime(path, ns=(before[3], before[3]))
        if repository.manifest_bytes(path.stem) != raw:
            atomic_bytes(path, raw)
            raise ValueError("backup manifest readback mismatch")
        if prior_record is not None:
            repository._write_verification_record(
                path.stem,
                {
                    "createdAt": prior_record["createdAt"],
                    "verification": {"verifiedAt": prior_record["verifiedAt"]},
                },
                published,
            )
        count += 1
        original += len(raw)
        after += path.stat().st_size
    return {"convertedManifests": count, "originalBytes": original, "descriptorBytes": after}


def _nightly_batch(service, target, operation, remaining, *, progress=None) -> dict:
    from .background_backup import deployment_requested

    def report(details):
        if progress:
            progress({"phase": "packing-" + target, **details})

    window = PackWindow(
        NIGHTLY_SECONDS, should_yield=lambda: deployment_requested(service), progress=report
    )
    result = operation(max_files=NIGHTLY_FILES, max_bytes=NIGHTLY_BYTES, window=window)
    count = remaining()
    return {
        **result,
        "seconds": round(time.monotonic() - window.started, 3),
        "remainingFiles": count,
        "limitReason": (window.reason or "new-publications") if count else None,
    }


def nightly_packs(
    service: Path, state: Path, backup_id: str, *, progress=None, repository=None
) -> dict:
    """Append sealed batches after a fresh verified backup; never force activation."""
    from .background_backup import deployment_requested
    from .backup_repository import exclusive_lock
    from .physical_recovery import compression_enabled
    from .recovery_pack_sharing import enabled as sharing_enabled
    from .recovery_pack_sharing import share
    from .sealed_compression import compress_repository, raw_candidates
    from .storage_compatibility import verify_retained_readers

    expected = (service / "backups/repository").resolve()
    repository = repository or BackupRepository(expected, progress=progress)
    if repository.root != expected:
        raise ValueError("nightly packing repository belongs to another service")
    if not enabled(state) or not enabled(repository.root):
        return {"enabled": False}
    with exclusive_lock(service / ".deployment.lock"), exclusive_lock(repository.lock):
        readers = verify_retained_readers(service, object_packs=True)
        manifest = repository.read_manifest(backup_id)
        if manifest.get("sourceState") != str(state.resolve()):
            raise ValueError("nightly recovery does not belong to the active state")
        if datetime.fromisoformat(manifest["createdAt"]) < datetime.now(UTC) - timedelta(days=1):
            raise ValueError("nightly packing needs a recovery point from the last 24 hours")
        if not repository._verify(manifest).get("snapshotRunId"):
            raise ValueError("nightly packing requires independent published-state recovery")
        journals = service / "maintenance/object-packs"
        sharing_result = {"enabled": False}
        if sharing_enabled(repository):
            sharing_window = PackWindow(
                NIGHTLY_SECONDS,
                should_yield=lambda: deployment_requested(service),
                progress=(lambda details: progress({"phase": "sharing-recovery-packs", **details}))
                if progress
                else None,
            )
            sharing_result = {
                "enabled": True,
                **share(repository, journals / "recovery-sharing", window=sharing_window),
            }
        compression_result = {"enabled": False}
        if compression_enabled(repository):
            sealed_readers = verify_retained_readers(service, sealed_blobs=True)
            compression_result = {
                "enabled": True,
                "readers": sealed_readers,
                **_nightly_batch(
                    service,
                    "sealed-recovery",
                    lambda **budgets: compress_repository(
                        repository, journals / "sealed-recovery", **budgets
                    ),
                    lambda: sum(1 for _ in raw_candidates(repository)),
                    progress=progress,
                ),
            }
        state_result = _nightly_batch(
            service,
            "state",
            lambda **budgets: pack_state(state, journals / "state", **budgets),
            lambda: sum(1 for _ in artifact_candidates(state / "artifacts")),
            progress=progress,
        )
        backup_result = _nightly_batch(
            service,
            "backups",
            lambda **budgets: pack_repository(repository, journals / "backups", **budgets),
            lambda: (
                sum(1 for _ in artifact_candidates(repository.packed_store.root))
                + sum(1 for p in repository.root.glob("packed/*.json") if _DIGEST.fullmatch(p.stem))
                + sum(1 for _ in packable_blobs(repository))
            ),
            progress=progress,
        )
        result = {
            "enabled": True,
            "readers": readers,
            "sharing": sharing_result,
            "compression": compression_result,
            "state": state_result,
            "backups": backup_result,
            "catalog": (
                {"deferred": "deployment-request"}
                if "deployment-request"
                in (state_result["limitReason"], backup_result["limitReason"])
                else compact_manifests(repository)
            ),
        }
        atomic_json(journals / "latest.json", result)
        return result
