"""Incremental recovery of physical chunks and packs, without expanding history.

The SQLite journal is a disposable acceleration index. Published manifests and
independent, checksum-addressed files remain authoritative. Each publication
reads every physical file, checks the complete reference graph and opens the
current snapshot; no historical logical envelope is repeatedly reconstructed.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .backup import DATABASE_NAME
from .backup_repository import (
    _BACKUP_ID,
    _DIGEST,
    MAX_BACKUP_UTC,
    MIN_BACKUP_UTC,
    VERIFICATIONS_DIR,
    _normalize_stamp,
    _persistent_stamp,
    _safe_relative,
    atomic_json,
    exclusive_lock,
    manifest_matches_verification,
    parse_backup_id_utc,
    parse_bounded_utc,
    read_manifest_payload,
    read_verification_record,
)
from .infrastructure import ContentAddressedArtifactStore, SnapshotIntegrityError, compressed_json
from .infrastructure.durable_files import sync_directory
from .infrastructure.object_packs import decode as decode_pack
from .infrastructure.verified_chunks import ChunkPathCache
from .recovery_checkpoint import FORMAT, check_snapshot, copy_independent

COMPRESSION_POLICY = "compressed-recovery-policy.json"


def compression_enabled(repository) -> bool:
    path = repository.root / COMPRESSION_POLICY
    if path.is_symlink():
        raise ValueError("recovery compression policy must not be a symlink")
    return path.is_file() and json.loads(path.read_bytes()) == {
        "schemaVersion": 1,
        "enabled": True,
    }


def raw_path(repository, digest: str) -> Path:
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("invalid recovery digest")
    path = repository.root / "physical" / digest[:2] / digest
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise ValueError("recovery objects must not be symlinks")
    return path


def digest_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def validate_tree(tree: Path, files: dict, progress=None) -> dict:
    """Check stored bytes/locators once and dependencies without expanding versions."""
    if DATABASE_NAME not in files:
        raise ValueError("recovery database is missing")
    store = ContentAddressedArtifactStore(tree / "artifacts")
    artifact_ids = set()
    chunks = set()
    descriptors = []
    packed_records = {}
    snapshot_refs = set()

    def artifact(artifact_id: str, raw: bytes) -> None:
        if not _DIGEST.fullmatch(artifact_id):
            raise ValueError("invalid recovery artifact id")
        value = json.loads(compressed_json.decode(raw))
        if "$format" in value:
            if value.get("artifactId") != artifact_id:
                raise ValueError("recovery descriptor identity mismatch")
            descriptors.append(value)
        else:
            # Small/legacy JSON records are checked directly. Large historical
            # chunked envelopes are validated by their immutable physical closure.
            from .storage_migration import verified_envelope

            verified_envelope(compressed_json.decode(raw), artifact_id)
        artifact_ids.add(artifact_id)

    try:
        for number, name in enumerate(files, 1):
            path = tree / _safe_relative(name)
            if path.is_symlink() or not path.is_file():
                raise ValueError("recovery file is missing or a symlink")
            if name == DATABASE_NAME or files[name].get("sqlite"):
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
                ) as db:
                    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise ValueError("recovery database integrity failed")
                    if db.execute("PRAGMA foreign_key_check").fetchall():
                        raise ValueError("recovery database foreign key check failed")
            if name.startswith("artifacts/object-packs/blocks/") and name.endswith(".pack"):
                content = path.read_bytes()
                if hashlib.sha256(content).hexdigest() != path.stem:
                    raise ValueError("recovery pack checksum mismatch")
                entries, data = decode_pack(content)
                for key, (offset, length, digest) in entries.items():
                    location = (path.stem, offset, length, digest)
                    if key in packed_records and any(
                        row[3] != digest for row in packed_records[key]
                    ):
                        raise ValueError("conflicting recovery pack records")
                    packed_records.setdefault(key, set()).add(location)
                    if key.startswith("artifact/"):
                        artifact(key[9:], data[offset : offset + length])
                    elif key.startswith(("json/", "history/")):
                        if digest != key.split("/", 1)[1]:
                            raise ValueError("recovery chunk identity mismatch")
                        chunks.add(key)
            elif name.startswith(
                ("artifacts/json-chunks/", "artifacts/history-chunks/")
            ) and name.endswith(".gz"):
                raw = gzip.decompress(path.read_bytes())
                if hashlib.sha256(raw).hexdigest() != path.stem:
                    raise ValueError("recovery chunk checksum mismatch")
                chunks.add(("json/" if "json-chunks/" in name else "history/") + path.stem)
            elif name.startswith("artifacts/sha256/") and _DIGEST.fullmatch(path.name):
                if name + ".meta.json" in files:
                    store.get_ref(path.name)
                    artifact_ids.add(path.name)
                else:
                    artifact(path.name, path.read_bytes())
            elif name.startswith("snapshots/") and name.endswith("/manifest.json"):
                manifest = json.loads(compressed_json.decode(path.read_bytes()))
                refs = manifest.get("artifacts") if isinstance(manifest, dict) else None
                if not isinstance(refs, list):
                    raise ValueError(f"invalid historical snapshot manifest: {name}")
                for ref in refs:
                    artifact_id = ref.get("artifact_id") if isinstance(ref, dict) else None
                    dependencies = (
                        ref.get("dependency_artifact_ids", []) if isinstance(ref, dict) else None
                    )
                    if (
                        not isinstance(artifact_id, str)
                        or not _DIGEST.fullmatch(artifact_id)
                        or not isinstance(dependencies, list)
                        or any(
                            not isinstance(value, str) or not _DIGEST.fullmatch(value)
                            for value in dependencies
                        )
                    ):
                        raise ValueError(f"invalid historical snapshot artifact reference: {name}")
                    snapshot_refs.add(artifact_id)
                    snapshot_refs.update(dependencies)
            if progress and number % 128 == 0:
                progress(
                    {
                        "phase": "verifying-physical-closure",
                        "files": number,
                        "totalFiles": len(files),
                    }
                )
        index = tree / "artifacts/object-packs/index.sqlite3"
        if packed_records and not index.is_file():
            raise ValueError("recovery pack index missing")
        if index.is_file():
            with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                indexed = {
                    r[0]: tuple(r[1:])
                    for r in db.execute("SELECT key,pack,offset,size,digest FROM records")
                }
            # Unindexed sealed files may precede an interrupted publication;
            # every indexed entry must match the self-describing pack exactly.
            if any(
                location not in packed_records.get(key, set()) for key, location in indexed.items()
            ):
                raise ValueError("recovery locator does not match sealed records")
            accessible = {k[9:] for k in indexed if k.startswith("artifact/")}
            artifact_ids = {
                a for a in artifact_ids if f"artifacts/sha256/{a}" in files
            } | accessible
            chunks = {
                c
                for c in chunks
                if c in indexed
                or (
                    f"artifacts/{'json-chunks' if c.startswith('json/') else 'history-chunks'}/{c.split('/')[1][:2]}/{c.split('/')[1]}.gz"
                    in files
                )
            }
        if not snapshot_refs.issubset(artifact_ids):
            raise ValueError("recovery snapshot references a missing artifact or dependency")
        path_cache = ChunkPathCache()
        reference_keys = {}
        for number, descriptor in enumerate(descriptors, 1):
            for chunk in store.logical_paths(descriptor, path_cache=path_cache):
                key = reference_keys.get(chunk)
                if key is None:
                    key = (
                        "json/" if chunk.parent.parent.name == "json-chunks" else "history/"
                    ) + chunk.stem
                    reference_keys[chunk] = key
                if key not in chunks:
                    raise ValueError("recovery descriptor references a missing chunk")
            if progress and (number % 128 == 0 or number == len(descriptors)):
                progress(
                    {
                        "phase": "verifying-descriptor-references",
                        "descriptors": number,
                        "totalDescriptors": len(descriptors),
                    }
                )
        return {
            "snapshotRunId": check_snapshot(tree),
            "artifacts": len(artifact_ids),
            "chunks": len(chunks),
        }
    finally:
        store.packs.close()


CHECKPOINT_RECEIPT = "checkpoint.json"
REJECTED_RECEIPT = "checkpoint.rejected.json"
CONFLICT_RECEIPT = "checkpoint.manifest-conflict.json"
CONFLICT_REASON = "checkpoint receipt or state conflicts with the published manifest"
CHECKPOINT_ISSUE = "checkpoint.issue.json"


class CheckpointIntegrityError(ValueError):
    """An unpublished checkpoint has a deterministic integrity failure."""


class CheckpointReceiptError(RuntimeError):
    """An individual queue item could not be reconciled with the repository."""


def _utc_instant(value: str) -> datetime:
    return parse_bounded_utc(value)


def _valid_result(result: object, checkpoint_id: str, created_at: str) -> bool:
    if not isinstance(result, dict):
        return False
    try:
        _utc_instant(result["verifiedAt"])
        return (
            result["id"] == checkpoint_id
            and _utc_instant(result["createdAt"]) == _utc_instant(created_at)
            and Path(result["manifest"]).name == f"{checkpoint_id}.json"
            and result["archiveStatus"] == "verified"
            and type(result["files"]) is int
            and result["files"] > 0
            and type(result["logicalBytes"]) is int
            and result["logicalBytes"] >= 0
            and (result["snapshotRunId"] is None or isinstance(result["snapshotRunId"], str))
        )
    except (KeyError, OverflowError, TypeError, ValueError):
        return False


def _valid_skipped_files(value: object) -> bool:
    if value is None:
        return True
    return isinstance(value, dict) and all(
        isinstance(name, str) and isinstance(entry, dict) and isinstance(entry.get("reason"), str)
        for name, entry in value.items()
    )


def has_verified_terminal_receipt(
    root: Path, checkpoint_id: str, *, max_bytes: int = 64 * 1024
) -> bool:
    """Bounded check for a verified terminal checkpoint receipt with no pending staging."""
    if not isinstance(checkpoint_id, str) or not _BACKUP_ID.fullmatch(checkpoint_id):
        return False
    checkpoints = root / "checkpoints"
    directory = checkpoints / checkpoint_id
    try:
        if (
            checkpoints.is_symlink()
            or directory.is_symlink()
            or not stat.S_ISDIR(directory.lstat().st_mode)
        ):
            return False
        for pending_entry in (directory / CHECKPOINT_ISSUE, directory / "state"):
            try:
                pending_entry.lstat()
            except FileNotFoundError:
                continue
            return False
        receipt = directory / CHECKPOINT_RECEIPT
        if receipt.is_symlink():
            return False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(receipt, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return False
        metadata = json.loads(raw)
        if not isinstance(metadata, dict):
            return False
        _utc_instant(metadata["createdAt"])
        return (
            metadata.get("format") == FORMAT
            and metadata.get("id") == checkpoint_id
            and metadata.get("archived") is True
            and isinstance(metadata.get("sourceState"), str)
            and _valid_skipped_files(metadata.get("skippedFiles"))
            and _valid_result(metadata.get("result"), checkpoint_id, metadata["createdAt"])
        )
    except (OSError, KeyError, OverflowError, RecursionError, TypeError, ValueError):
        return False


_DATETIME_MIN_UTC = datetime.min.replace(tzinfo=UTC)


def _minus_one_second(instant: datetime) -> datetime:
    return (
        _DATETIME_MIN_UTC
        if instant <= _DATETIME_MIN_UTC + timedelta(seconds=1)
        else instant - timedelta(seconds=1)
    )


def _checkpoint_reconciled(root: Path, backup_id: str) -> bool:
    """Return False when a queued checkpoint directory is still pending reconciliation."""
    checkpoints = root / "checkpoints"
    try:
        if checkpoints.is_symlink():
            return False
        directory = checkpoints / backup_id
        info = directory.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    if has_verified_terminal_receipt(root, backup_id):
        return True
    try:
        receipt = directory / CHECKPOINT_RECEIPT
        if receipt.exists() or receipt.is_symlink():
            return False
        issue = checkpoint_issue(directory)
        return issue is not None and issue.get("kind") == "damaged-receipt"
    except (CheckpointReceiptError, OSError):
        return False


def latest_verified_manifest(
    root: Path,
    *,
    since: datetime | None = None,
    exclude_id: str | None = None,
    first_match: bool = False,
) -> tuple[str, datetime] | None:
    """Bounded scan for a recovery point whose manifest matches its publish-time SHA-256.

    Readiness never runs full recovery verification. Legacy 1.97.2 manifests
    without a durable verification record are conservatively ignored here.
    """
    snapshots = root / "snapshots"
    verifications = root / VERIFICATIONS_DIR
    try:
        if (
            snapshots.is_symlink()
            or not stat.S_ISDIR(snapshots.lstat().st_mode)
            or verifications.is_symlink()
            or not stat.S_ISDIR(verifications.lstat().st_mode)
        ):
            return None
        if since is not None:
            if since.utcoffset() is None:
                return None
            since_utc = since.astimezone(UTC)
            if not MIN_BACKUP_UTC <= since_utc <= MAX_BACKUP_UTC:
                return None
            min_second = _minus_one_second(since_utc.replace(microsecond=0))
        else:
            since_utc = None
            min_second = None
        candidates: list[tuple[datetime, str]] = []
        with os.scandir(verifications) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".json"):
                    continue
                backup_id = name[:-5]
                if backup_id == exclude_id or not _BACKUP_ID.fullmatch(backup_id):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    id_second = parse_backup_id_utc(backup_id)
                except (OSError, ValueError):
                    continue
                if min_second is not None and id_second < min_second:
                    continue
                candidates.append((id_second, backup_id))
    except (OSError, OverflowError, ValueError):
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best: tuple[str, datetime] | None = None
    best_second: datetime | None = None
    for id_second, backup_id in candidates:
        if best_second is not None and id_second < _minus_one_second(best_second):
            break
        record = read_verification_record(root, backup_id)
        if record is None:
            continue
        created_at = record["createdAtInstant"]
        if since_utc is not None and created_at <= since_utc:
            continue
        if not _checkpoint_reconciled(root, backup_id):
            continue
        if not manifest_matches_verification(snapshots / (backup_id + ".json"), record):
            continue
        if first_match:
            return backup_id, created_at
        if best is None or created_at > best[1]:
            best = (backup_id, created_at)
            best_second = id_second
    return best


def read_checkpoint_metadata(path: Path, checkpoint_id: str) -> dict:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("checkpoint receipt must be a regular file")
        metadata = json.loads(path.read_bytes())
        _utc_instant(metadata["createdAt"])
        if (
            metadata.get("format") != FORMAT
            or metadata.get("id") != checkpoint_id
            or type(metadata.get("archived", False)) is not bool
            or not isinstance(metadata["sourceState"], str)
            or not _valid_skipped_files(metadata.get("skippedFiles"))
            or (
                not metadata.get("archived")
                and (
                    not isinstance(metadata["files"], dict)
                    or DATABASE_NAME not in metadata["files"]
                    or not isinstance(metadata.get("label"), str)
                    or not {"snapshotRunId", "checkpointSeconds"} <= metadata.keys()
                )
            )
        ):
            raise ValueError("invalid checkpoint metadata")
        metadata.setdefault("skippedFiles", {})
    except (
        FileNotFoundError,
        NotADirectoryError,
        KeyError,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
    ) as exc:
        raise CheckpointIntegrityError("invalid or missing checkpoint receipt") from exc
    except OSError as exc:
        raise CheckpointReceiptError(f"checkpoint receipt unavailable: {exc}") from exc
    return metadata


def checkpoint_issue(directory: Path) -> dict | None:
    path = directory / CHECKPOINT_ISSUE
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("checkpoint issue must be a regular file")
        issue = json.loads(path.read_bytes())
        if issue["kind"] not in {"rejected", "damaged-receipt", "manifest-conflict"}:
            raise ValueError("unknown checkpoint issue")
        if not isinstance(issue["reason"], str):
            raise ValueError("invalid checkpoint issue reason")
        _utc_instant(issue["recordedAt"])
        return issue
    except FileNotFoundError:
        return None
    except (OSError, KeyError, OverflowError, RecursionError, TypeError, ValueError) as exc:
        raise CheckpointReceiptError(f"checkpoint issue unavailable: {exc}") from exc


def _move_receipt(directory: Path, kind: str) -> None:
    receipt = directory / CHECKPOINT_RECEIPT
    try:
        receipt.lstat()
    except FileNotFoundError:
        return
    preserved = directory / f"checkpoint.{kind}.json"
    if preserved.exists() or preserved.is_symlink():
        raise CheckpointReceiptError("checkpoint has an additional receipt; preserved both")
    receipt.rename(preserved)
    sync_directory(directory)


def _record_issue(
    directory: Path, kind: str, reason: str, on_issue, *, recorded_at: str | None = None
) -> dict:
    issue = checkpoint_issue(directory)
    move_first = kind in {"rejected", "manifest-conflict"}
    if move_first:
        # Older scanners only see checkpoint.json. Its removal is the first
        # durable step, even if the diagnostic record never gets written.
        _move_receipt(directory, kind)
    if issue is None or issue["kind"] != kind:
        issue = {
            "kind": kind,
            "reason": reason,
            "recordedAt": recorded_at or datetime.now(UTC).isoformat(),
        }
        atomic_json(directory / CHECKPOINT_ISSUE, issue)
    if not move_first:
        _move_receipt(directory, kind)
    if on_issue:
        on_issue(issue)
    return issue


def _recover_rejection(repository, directory: Path, receipt: Path) -> str:
    """Recheck the original receipt and tree without writing archival objects."""
    try:
        metadata = read_checkpoint_metadata(receipt, directory.name)
        if metadata.get("archived"):
            raise CheckpointIntegrityError("archived checkpoint receipt has no published manifest")
        tree = directory / "state"
        if tree.is_symlink() or not tree.is_dir():
            raise CheckpointIntegrityError("checkpoint state is missing or a symlink")
        checked = set()
        for name, entry in metadata["files"].items():
            _check_file(tree, name, entry, checked)
        verified = _validate_checkpoint_tree(tree, metadata["files"], repository.progress)
        if verified["snapshotRunId"] != metadata["snapshotRunId"]:
            raise CheckpointIntegrityError("checkpoint snapshot identity changed")
    except CheckpointIntegrityError as exc:
        return str(exc)
    return "checkpoint was isolated before its rejection reason was recorded"


def _published_checkpoint_with_bytes(repository, checkpoint_id: str) -> tuple[dict, bytes] | None:
    try:
        path = repository.manifest_path(checkpoint_id)
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("published checkpoint manifest must be a regular file")
        except FileNotFoundError:
            return None
        raw = path.read_bytes()
        manifest = read_manifest_payload(raw, checkpoint_id, lambda: repository.manifest_catalog)
        _utc_instant(manifest["createdAt"])
        if (
            manifest["id"] != checkpoint_id
            or manifest["schemaVersion"] != 1
            or manifest["artifactEncoding"] != "sealed"
            or not isinstance(manifest["sourceState"], str)
            or not isinstance(manifest["label"], str)
            or not isinstance(manifest["files"], dict)
            or DATABASE_NAME not in manifest["files"]
            or not isinstance(manifest["verification"], dict)
        ):
            raise ValueError("published manifest is not a matching checkpoint")
        _utc_instant(manifest["verification"]["verifiedAt"])
        return manifest, raw
    except (OSError, KeyError, OverflowError, RecursionError, TypeError, ValueError) as exc:
        raise CheckpointReceiptError(f"published checkpoint manifest unavailable: {exc}") from exc


def _published_checkpoint(repository, checkpoint_id: str) -> dict | None:
    published = _published_checkpoint_with_bytes(repository, checkpoint_id)
    return None if published is None else published[0]


def _reconcile_published(
    repository,
    directory,
    manifest,
    metadata,
    receipt_error,
    on_verified,
    on_issue,
    *,
    manifest_bytes: bytes | None = None,
):
    checkpoint_id = manifest["id"]
    tree = directory / "state"
    # The manifest was published only after full verification. Check its
    # independent byte pool again before trusting any surviving receipt.
    verified = repository._verify(manifest)
    published = manifest["verification"]
    if any(
        verified[key] != published.get(key) for key in ("files", "logicalBytes", "snapshotRunId")
    ):
        raise CheckpointReceiptError("published checkpoint does not match its verification record")
    issue = checkpoint_issue(directory)
    result = {
        "id": checkpoint_id,
        "createdAt": manifest["createdAt"],
        "manifest": str(repository.manifest_path(checkpoint_id)),
        **verified,
        "verifiedAt": published["verifiedAt"],
        "archiveStatus": "verified",
    }
    conflict = issue is not None and issue["kind"] == "manifest-conflict"
    if metadata is not None:
        conflict = (
            _utc_instant(metadata["createdAt"]) != _utc_instant(manifest["createdAt"])
            or metadata["sourceState"] != manifest["sourceState"]
        )
        if metadata.get("archived"):
            previous = metadata.get("result")
            if not _valid_result(previous, checkpoint_id, metadata["createdAt"]):
                receipt_error = "invalid archived checkpoint result"
            elif any(
                previous[key] != result[key]
                for key in ("files", "logicalBytes", "snapshotRunId", "verifiedAt")
            ):
                conflict = True
            else:
                result = {**previous, **result}
        else:
            conflict = conflict or (
                metadata["label"] != manifest["label"]
                or metadata["snapshotRunId"] != verified["snapshotRunId"]
                or metadata["files"].keys() != manifest["files"].keys()
            )
            if not conflict:
                try:
                    if tree.is_symlink() or not tree.is_dir():
                        raise CheckpointIntegrityError("published checkpoint staging is missing")
                    checked = set()
                    total_files = len(metadata["files"])
                    last_check = time.monotonic()
                    repository._progress(
                        "reconciling-published-checkpoint",
                        files=0,
                        totalFiles=total_files,
                    )
                    for number, (name, entry) in enumerate(metadata["files"].items(), 1):
                        source = _check_file(tree, name, entry, checked)
                        archived = manifest["files"][name]
                        if any(
                            entry[key] != archived.get(key) for key in ("mode", "size", "sqlite")
                        ) or (digest_file(source) != archived["sha256"]):
                            raise CheckpointIntegrityError(
                                "checkpoint bytes differ from the published manifest"
                            )
                        now = time.monotonic()
                        if number % 128 == 0 or number == total_files or now - last_check >= 1.0:
                            last_check = now
                            repository._progress(
                                "reconciling-published-checkpoint",
                                files=number,
                                totalFiles=total_files,
                            )
                except CheckpointIntegrityError:
                    conflict = True
            result["checkpointSeconds"] = metadata["checkpointSeconds"]
    if conflict:
        _record_issue(directory, "manifest-conflict", CONFLICT_REASON, on_issue)
        raise CheckpointReceiptError(CONFLICT_REASON)
    if manifest_bytes is not None:
        repository._write_verification_record(checkpoint_id, manifest, manifest_bytes)
    if not receipt_error and not issue:
        skipped_files = metadata.get("skippedFiles", {}) if metadata is not None else {}
        _write_archive_receipt(directory, manifest, result, skipped_files=skipped_files)
    if on_verified:
        on_verified(result)
    if receipt_error or issue:
        _record_issue(directory, "damaged-receipt", receipt_error or issue["reason"], on_issue)
    # A repaired receipt does not give permission to delete unconfirmed state.
    if not receipt_error and not issue and tree.exists():
        shutil.rmtree(tree)
    return result


def _write_archive_receipt(
    directory: Path,
    manifest: dict,
    result: dict,
    *,
    skipped_files: dict | None = None,
) -> None:
    atomic_json(
        directory / CHECKPOINT_RECEIPT,
        {
            "format": FORMAT,
            "id": manifest["id"],
            "archived": True,
            "sourceState": manifest["sourceState"],
            "createdAt": manifest["createdAt"],
            "skippedFiles": {} if skipped_files is None else skipped_files,
            "result": result,
        },
    )


def _check_file(tree: Path, name: str, entry: dict, checked_directories: set[Path]) -> Path:
    try:
        relative = _safe_relative(name)
        directory = tree
        for component in relative.parts[:-1]:
            directory = directory / component
            if directory not in checked_directories:
                if directory.is_symlink():
                    raise ValueError("checkpoint directory is a symlink")
                checked_directories.add(directory)
        source = tree / relative
        info = source.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not isinstance(entry, dict)
            or info.st_size != entry["size"]
            or type(entry["mode"]) is not int
            or type(entry["sqlite"]) is not bool
            or "sourceStamp" not in entry
            or _persistent_stamp(info) != _normalize_stamp(entry["checkpointStamp"])
        ):
            raise ValueError("changed checkpoint file")
    except (FileNotFoundError, NotADirectoryError, ValueError, KeyError, TypeError) as exc:
        raise CheckpointIntegrityError(f"checkpoint changed before archival: {name}") from exc
    return source


def _cached_digest(previous, stamp):
    if not previous or stamp is None:
        return None
    try:
        stored = _normalize_stamp(json.loads(previous[0]))
    except (ValueError, TypeError):
        return None
    return previous[1] if stored == stamp else None


def archive_checkpoint(repository, checkpoint_id: str, *, on_verified=None, on_issue=None) -> dict:
    if not _BACKUP_ID.fullmatch(checkpoint_id):
        raise ValueError("invalid backup id")
    with exclusive_lock(repository.lock):
        directory = repository.root / "checkpoints" / checkpoint_id
        if directory.parent.is_symlink():
            raise ValueError("backup queue must not be a symlink")
        if directory.is_symlink() or not directory.is_dir():
            raise CheckpointReceiptError("checkpoint path is not a regular directory")
        conflict = directory / CONFLICT_RECEIPT
        if conflict.exists() or conflict.is_symlink():
            # The moved receipt commits the conflict even if the worker died
            # before recording the diagnostic. Keep both versions as evidence.
            moved_at = datetime.fromtimestamp(directory.stat().st_mtime, UTC).isoformat()
            _record_issue(
                directory, "manifest-conflict", CONFLICT_REASON, on_issue, recorded_at=moved_at
            )
            raise CheckpointReceiptError(CONFLICT_REASON)
        published = _published_checkpoint_with_bytes(repository, checkpoint_id)
        metadata = None
        receipt_error = None
        try:
            metadata = read_checkpoint_metadata(directory / CHECKPOINT_RECEIPT, checkpoint_id)
        except CheckpointIntegrityError as exc:
            receipt_error = str(exc)
        if published is not None:
            manifest, manifest_bytes = published
            return _reconcile_published(
                repository,
                directory,
                manifest,
                metadata,
                receipt_error,
                on_verified,
                on_issue,
                manifest_bytes=manifest_bytes,
            )
        issue = checkpoint_issue(directory)
        if issue and issue["kind"] != "rejected":
            raise CheckpointReceiptError("previously published checkpoint manifest is unavailable")
        preserved = directory / REJECTED_RECEIPT
        if not issue and (preserved.exists() or preserved.is_symlink()):
            moved_at = datetime.fromtimestamp(directory.stat().st_mtime, UTC).isoformat()
            reason = _recover_rejection(repository, directory, preserved)
            _record_issue(directory, "rejected", reason, on_issue, recorded_at=moved_at)
            raise CheckpointIntegrityError(reason)
        try:
            if issue:
                raise CheckpointIntegrityError(issue["reason"])
            if receipt_error:
                raise CheckpointIntegrityError(receipt_error)
            if metadata.get("archived"):
                raise CheckpointIntegrityError(
                    "archived checkpoint receipt has no published manifest"
                )
            result = _archive_unpublished(repository, directory, metadata, on_verified)
        except CheckpointIntegrityError as exc:
            if on_issue:
                _record_issue(directory, "rejected", str(exc), on_issue)
            raise
        return result


def _validate_checkpoint_tree(tree: Path, files: dict, progress) -> dict:
    callback_error = None

    def report(details):
        nonlocal callback_error
        try:
            progress(details)
        except Exception as exc:
            callback_error = exc
            raise

    try:
        return validate_tree(tree, files, report if progress else None)
    except (
        ValueError,
        KeyError,
        EOFError,
        gzip.BadGzipFile,
        SnapshotIntegrityError,
        sqlite3.DatabaseError,
    ) as exc:
        if exc is callback_error:
            raise
        cause = exc
        while cause is not None:
            if isinstance(cause, OSError) and not isinstance(cause, gzip.BadGzipFile):
                raise
            if isinstance(cause, sqlite3.DatabaseError) and (
                getattr(cause, "sqlite_errorcode", 0) & 0xFF
            ) not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                raise
            cause = cause.__cause__
        raise CheckpointIntegrityError(f"checkpoint failed verification: {exc}") from exc


def _archive_unpublished(repository, directory: Path, metadata: dict, on_verified) -> dict:
    checkpoint_id = directory.name
    tree = directory / "state"
    if tree.is_symlink() or not tree.is_dir():
        raise CheckpointIntegrityError("checkpoint state is missing or a symlink")
    started = time.monotonic()
    compressed = compression_enabled(repository)
    from .recovery_pack_sharing import enabled as sharing_enabled
    from .recovery_pack_sharing import structured_file

    sharing = sharing_enabled(repository)
    files = {}
    checked_directories: set[Path] = set()
    reused = written = 0
    journal = repository.root / "physical-journal.sqlite3"
    if journal.is_symlink():
        raise ValueError("recovery journal must not be a symlink")
    with closing(sqlite3.connect(journal)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, stamp TEXT, digest TEXT NOT NULL) WITHOUT ROWID"
        )
        try:
            for number, (name, source_entry) in enumerate(metadata["files"].items(), 1):
                source = _check_file(tree, name, source_entry, checked_directories)
                key = metadata["sourceState"] + "/" + name
                stamp = _normalize_stamp(source_entry["sourceStamp"])
                previous = db.execute(
                    "SELECT stamp,digest FROM files WHERE path=?", (key,)
                ).fetchone()
                digest = _cached_digest(previous, stamp) or digest_file(source)
                target = raw_path(repository, digest)
                if target.is_file() or (compressed and repository.has_blob(digest)):
                    reused += 1
                elif compressed and not (sharing and structured_file(name)):
                    from .sealed_compression import store_gzip

                    written += store_gzip(repository, source, digest)
                else:
                    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                    temporary = target.with_name(".pending-" + digest)
                    temporary.unlink(missing_ok=True)
                    try:
                        copy_independent(source, temporary)
                        if digest_file(temporary) != digest:
                            raise ValueError("recovery copy checksum mismatch")
                        with temporary.open("rb") as handle:
                            os.fsync(handle.fileno())
                        temporary.chmod(0o600)
                        temporary.replace(target)
                        sync_directory(target.parent)
                    finally:
                        temporary.unlink(missing_ok=True)
                    written += source_entry["size"]
                files[name] = {
                    "sha256": digest,
                    "size": source_entry["size"],
                    "mode": source_entry["mode"],
                    "sqlite": source_entry["sqlite"],
                }
                db.execute(
                    "INSERT OR REPLACE INTO files VALUES (?,?,?)",
                    (
                        key,
                        json.dumps(source_entry["sourceStamp"] if stamp is not None else None),
                        digest,
                    ),
                )
                if number % 128 == 0:
                    db.commit()  # Survives a budget limit, SIGTERM or failed verification.
                    repository._progress(
                        "archiving-physical",
                        files=number,
                        totalFiles=len(metadata["files"]),
                        reusedFiles=reused,
                        writtenBytes=written,
                    )
        finally:
            db.commit()
    # Verify independent repository bytes, including reused objects, on
    # every publication. An acceleration journal never vouches for integrity.
    session = repository.verification_session
    before = session.fingerprint(repository, files) if session else None
    with repository.packs.scan_reads(), repository.packed_store.packs.scan_reads():
        verify_objects(repository, files, compare=tree)
    verified = _validate_checkpoint_tree(tree, files, repository.progress)
    if verified["snapshotRunId"] != metadata["snapshotRunId"]:
        raise CheckpointIntegrityError("checkpoint snapshot identity changed")
    verification = {
        "files": len(files),
        "logicalBytes": sum(e["size"] for e in files.values()),
        "verifiedAt": datetime.now(UTC).isoformat(),
        **verified,
    }
    manifest = {
        "schemaVersion": 1,
        "artifactEncoding": "sealed",
        "id": checkpoint_id,
        "createdAt": metadata["createdAt"],
        "sourceState": metadata["sourceState"],
        "label": metadata["label"],
        "files": files,
        "verification": verification,
    }
    if session:
        session.remember(repository, manifest, verification, before)
    repository._publish_manifest(checkpoint_id, manifest)
    result = {
        "id": checkpoint_id,
        "createdAt": metadata["createdAt"],
        "manifest": str(repository.manifest_path(checkpoint_id)),
        **verification,
        "checkpointSeconds": metadata["checkpointSeconds"],
        "archiveSeconds": round(time.monotonic() - started, 3),
        "reusedFiles": reused,
        "writtenBytes": written,
        "archiveStatus": "verified",
    }
    # Publish success before discarding the independent staging tree. If
    # interrupted here the next invocation can safely complete the cleanup.
    _write_archive_receipt(
        directory,
        manifest,
        result,
        skipped_files=metadata.get("skippedFiles", {}),
    )
    if on_verified:
        on_verified(result)
    shutil.rmtree(tree)
    repository._progress("backup-published", **result)
    return result


def _verification_order(repository, files: dict) -> list[tuple[str, dict]]:
    """Visit direct packed blobs together without changing reader precedence.

    Filename order scatters a recovery over cold blocks. A bounded cache then
    repeatedly decodes and recompresses the same records. Ordering metadata is
    only a locality hint: the normal reader still checks every byte and locator.
    """
    groups = {}
    for number, entry in enumerate(files.values(), 1):
        if number % 128 == 0:
            repository._progress("ordering-recovery-reads", files=number, totalFiles=len(files))
        digest = entry["sha256"]
        if digest in groups:
            continue
        group = ("individual", digest)
        if (
            not raw_path(repository, digest).is_file()
            and not repository.packed_path(digest).is_file()
            and repository.packs.location("descriptor/" + digest) is None
            and not repository.blob_path(digest).is_file()
        ):
            location = repository.packs.location("blob/" + digest)
            if location is not None:
                group = ("pack", location[0])
        groups[digest] = group
    return sorted(files.items(), key=lambda item: (groups[item[1]["sha256"]], item[0]))


def verify_objects(
    repository, files: dict, destination: Path | None = None, *, compare: Path | None = None
) -> None:
    checked = set()
    for number, (name, entry) in enumerate(_verification_order(repository, files), 1):
        relative = _safe_relative(name)
        size = entry.get("size")
        if type(size) is not int or size < 0:
            raise ValueError("invalid recovery file size")
        source = raw_path(repository, entry["sha256"])
        target = destination / relative if destination else None
        if source.is_file():
            if source.stat().st_size != size:
                raise ValueError("recovery object size mismatch")
            if entry["sha256"] not in checked:
                if digest_file(source) != entry["sha256"]:
                    raise ValueError("recovery object checksum mismatch")
                checked.add(entry["sha256"])
            if target:
                copy_independent(source, target)
        else:
            # Recovery files may use the same verified gzip/packed byte pool as
            # older logical backups. Never fall back past a corrupt raw alias.
            if target:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            digest = hashlib.sha256()
            length = 0
            with repository.open_blob(entry["sha256"]) as stream:
                output = target.open("wb") if target else None
                try:
                    while block := stream.read(1024 * 1024):
                        length += len(block)
                        if length > size:
                            raise ValueError("recovery object exceeds declared size")
                        digest.update(block)
                        if output:
                            output.write(block)
                finally:
                    if output:
                        output.close()
            if length != size or digest.hexdigest() != entry["sha256"]:
                raise ValueError("recovery object checksum or size mismatch")
        if compare and digest_file(compare / relative) != entry["sha256"]:
            raise ValueError("recovery journal does not match checkpoint bytes")
        if target:
            target.chmod(entry.get("mode", 0o600) & 0o700)
        if number % 128 == 0:
            repository._progress("verifying-physical-bytes", files=number, totalFiles=len(files))


def verify_manifest(repository, manifest: dict, destination: Path | None = None) -> dict:
    with (
        tempfile.TemporaryDirectory(prefix=".verify-physical-", dir=repository.root) as temporary,
        repository.packs.scan_reads(),
        repository.packed_store.packs.scan_reads(),
    ):
        tree = destination or Path(temporary) / "state"
        tree.mkdir(parents=True, exist_ok=True, mode=0o700)
        verify_objects(repository, manifest["files"], tree)
        verified = validate_tree(tree, manifest["files"], repository.progress)
        return {
            "files": len(manifest["files"]),
            "logicalBytes": sum(e["size"] for e in manifest["files"].values()),
            "verifiedAt": datetime.now(UTC).isoformat(),
            **verified,
        }
