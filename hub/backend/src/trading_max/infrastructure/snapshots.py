"""Immutable snapshot publication for the Trading Max application state.

Snapshots are a small index over content-addressed artifacts. The index is
written only after every artifact has been stored successfully, and the
latest.json pointer is replaced atomically. Readers therefore either see the
previous complete snapshot or the new complete snapshot; they can never
observe a half-published run.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from heapq import nlargest
from pathlib import Path
from weakref import WeakValueDictionary

from trading_max.domain import ArtifactRef, JobScope, SnapshotManifest

from . import compressed_json
from .artifacts import ContentAddressedArtifactStore, StoredArtifact, StoredBytes
from .durable_files import commit_bytes, durable_directory, sync_directory

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: WeakValueDictionary[Path, threading.RLock] = WeakValueDictionary()
_LOCK_STATE = threading.local()


def _process_lock(root: Path) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(root)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[root] = lock
        return lock


class SnapshotIntegrityError(RuntimeError):
    """The latest pointer or manifest does not match its stored bytes."""


def _canonical_json(value: Mapping[str, object]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _snapshot_pointer(manifest: SnapshotManifest, content: bytes) -> dict[str, object]:
    return {
        "schema_version": 1,
        "run_id": manifest.run_id,
        "manifest_sha256": hashlib.sha256(content).hexdigest(),
        "published_at": manifest.created_at.isoformat(),
    }


def _atomic_write(path: Path, content: bytes) -> None:
    commit_bytes(path, content)


@dataclass(frozen=True, slots=True)
class StoredSnapshot:
    """A published manifest and its on-disk immutable location."""

    manifest: SnapshotManifest
    path: Path


class SnapshotStore:
    """Publish and read manifests without filesystem-time discovery."""

    def __init__(
        self, root: Path, *, artifacts: ContentAddressedArtifactStore | None = None
    ) -> None:
        self.root = root.expanduser().resolve()
        self.artifacts = artifacts or ContentAddressedArtifactStore(self.root / "artifacts")
        if self.artifacts.root != self.root / "artifacts":
            raise ValueError("snapshot artifact store must use the same state root")
        self.snapshots_root = self.root / "snapshots"
        self.latest_path = self.root / "latest.json"
        self.receipt_path = self.root / ".latest-receipt.json"
        self._process_lock = _process_lock(self.root)

    @contextmanager
    def publication_lock(self):
        """Order pointer replacements and commits that require the pointer to stay current."""
        durable_directory(self.root)
        depths = getattr(_LOCK_STATE, "depths", None)
        if depths is None:
            depths = {}
            _LOCK_STATE.depths = depths
        with self._process_lock:
            depth = depths.get(self.root, 0)
            if depth > 0:
                depths[self.root] = depth + 1
                try:
                    yield
                finally:
                    depths[self.root] = depth
                return
            with (self.root / ".publication.lock").open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX)
                depths[self.root] = 1
                try:
                    yield
                finally:
                    depths.pop(self.root, None)

    def publish(
        self,
        *,
        scope: JobScope,
        source: str,
        artifacts: Iterable[StoredArtifact | StoredBytes | ArtifactRef],
        created_at: datetime | None = None,
        prepare: Callable[[str], None] | None = None,
    ) -> StoredSnapshot:
        refs = [
            item.ref if isinstance(item, (StoredArtifact, StoredBytes)) else item
            for item in artifacts
        ]
        if not refs:
            raise ValueError("cannot publish an empty snapshot")
        durable_directory(self.snapshots_root)
        now = created_at or datetime.now(UTC)
        run_id = now.strftime("%Y%m%dT%H%M%S") + f"-{now.microsecond:06d}Z-{uuid.uuid4().hex[:8]}"
        manifest = SnapshotManifest(
            run_id=run_id,
            created_at=now,
            scope=scope,
            source=source,
            artifacts=refs,
        )
        raw = manifest.model_dump(mode="json", by_alias=False)
        content = _canonical_json(raw)
        final = self.snapshots_root / run_id / "manifest.json"
        stored = content + b"\n"
        if self.artifacts.storage_mode != "legacy":
            stored = compressed_json.encode(stored)
        pointer = _snapshot_pointer(manifest, content)
        with self.publication_lock():
            try:
                previous = self.latest(verify_artifacts=False)
            except SnapshotIntegrityError:
                previous = None
            if previous is not None:
                receipt = previous.path.with_name(".published")
                if not receipt.is_file():
                    _atomic_write(receipt, b"")
            if prepare is not None:
                prepare(run_id)
            pending = final.with_name(".pending-publication")
            pointer_bytes = _canonical_json(pointer) + b"\n"
            _atomic_write(pending, pointer_bytes)
            try:
                _atomic_write(final, stored)
                _atomic_write(self.latest_path, pointer_bytes)
            except BaseException:
                if not self.was_published(run_id):
                    final.unlink(missing_ok=True)
                    pending.unlink(missing_ok=True)
                    with suppress(OSError):
                        pending.parent.rmdir()
                raise
            pending.replace(self.receipt_path)
            sync_directory(self.root)
        return StoredSnapshot(manifest=manifest, path=final)

    def repair_latest(self) -> StoredSnapshot:
        with self.publication_lock():
            try:
                current = self.latest(verify_artifacts=False)
            except SnapshotIntegrityError:
                current = None
            if current is not None:
                raise SnapshotIntegrityError("latest snapshot pointer is already valid")
            receipt = json.loads(self.receipt_path.read_bytes())
            run_id = receipt.get("run_id") if isinstance(receipt, dict) else None
            if (
                not isinstance(run_id, str)
                or Path(run_id).name != run_id
                or run_id in {"", ".", ".."}
            ):
                raise SnapshotIntegrityError("invalid publication receipt")
            directory = self.snapshots_root / run_id
            if (directory / ".published").exists() or (directory / ".pending-publication").exists():
                raise SnapshotIntegrityError("superseded or incomplete publication")
            snapshot = self.load(run_id)
            manifest = snapshot.manifest
            content = _canonical_json(manifest.model_dump(mode="json", by_alias=False))
            if receipt != _snapshot_pointer(manifest, content):
                raise SnapshotIntegrityError("publication receipt does not match manifest")
            wal = self.root / "trading_max.db-wal"
            if wal.exists() and wal.stat().st_size:
                raise SnapshotIntegrityError(
                    "nonempty queue WAL; start and cleanly stop the Hub first"
                )
            database = (self.root / "trading_max.db").as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(database, uri=True)) as connection:
                jobs = connection.execute(
                    "SELECT trigger, job_id, scope FROM jobs WHERE snapshot_run_id = ? "
                    "AND status = 'succeeded'",
                    (run_id,),
                ).fetchall()
            if len(jobs) != 1:
                raise SnapshotIntegrityError("expected one successful queue receipt")
            trigger, job_id, scope = jobs[0]
            if trigger == "live":
                trigger = "intraday"
            if scope == "live":
                scope = "intraday"
            if manifest.source != f"{trigger}:{job_id}" or manifest.scope != scope:
                raise SnapshotIntegrityError("queue receipt does not match manifest")
            _atomic_write(self.latest_path, _canonical_json(receipt) + b"\n")
            return snapshot

    def was_published(self, run_id: str) -> bool:
        """Distinguish a visible run from an intent that never replaced the pointer."""
        if Path(run_id).name != run_id or run_id in {".", ".."}:
            return False
        with self.publication_lock():
            if (self.snapshots_root / run_id / ".published").is_file():
                return True
            try:
                return json.loads(self.latest_path.read_text(encoding="utf-8"))["run_id"] == run_id
            except (FileNotFoundError, KeyError, TypeError, ValueError):
                return False

    def find_publication(self, source: str) -> str | None:
        """Recover a published job by source if its queue intent is unavailable."""
        with self.publication_lock():
            current = self.latest(verify_artifacts=False)
            if current is not None and current.manifest.source == source:
                return current.manifest.run_id
            for snapshot in self.list(limit=100_000):
                run_id = snapshot.manifest.run_id
                if snapshot.manifest.source == source and self.was_published(run_id):
                    return run_id
        return None

    def load(self, run_id: str, *, verify_artifacts: bool = True) -> StoredSnapshot:
        path = self.snapshots_root / run_id / "manifest.json"
        if not path.is_file() or (
            path.with_name(".pending-publication").is_file() and not self.was_published(run_id)
        ):
            raise FileNotFoundError(f"snapshot not found: {run_id}")
        try:
            manifest = SnapshotManifest.model_validate_json(
                compressed_json.decode(path.read_bytes())
            )
        except Exception as exc:
            raise SnapshotIntegrityError(f"invalid snapshot manifest: {run_id}") from exc
        if verify_artifacts:
            for ref in manifest.artifacts:
                self.artifacts.get_ref(ref.artifact_id)
        return StoredSnapshot(manifest=manifest, path=path)

    def collect_artifact_ids(
        self,
        *,
        dates_by_key: Mapping[str, set[str] | frozenset[str] | None],
    ) -> dict[tuple[str, str], list[str]]:
        """Stream manifests once and return deduplicated artifact IDs for matching (key, day)."""

        active_keys = {
            key: allowed
            for key, allowed in dates_by_key.items()
            if allowed is None or bool(allowed)
        }
        if not active_keys or not self.snapshots_root.is_dir():
            return {}
        collected: dict[tuple[str, str], set[str]] = {}
        for directory in self.snapshots_root.iterdir():
            if directory.name.startswith(".") or not directory.is_dir():
                continue
            path = directory / "manifest.json"
            if not path.is_file():
                continue
            if (directory / ".pending-publication").is_file() and not self.was_published(
                directory.name
            ):
                continue
            try:
                raw = json.loads(compressed_json.decode(path.read_bytes()))
            except (FileNotFoundError, ValueError):
                continue
            if (
                not isinstance(raw, dict)
                or not isinstance(raw.get("run_id"), str)
                or not isinstance(raw.get("created_at"), str)
                or not isinstance(raw.get("artifacts"), list)
            ):
                continue
            created_day: str | None = None
            created_day_loaded = False
            for ref in raw["artifacts"]:
                if not isinstance(ref, dict):
                    continue
                key = ref.get("key")
                if not isinstance(key, str) or key not in active_keys:
                    continue
                artifact_id = ref.get("artifact_id")
                if not isinstance(artifact_id, str) or not artifact_id:
                    continue
                as_of = ref.get("as_of")
                if isinstance(as_of, str) and as_of:
                    day_iso = as_of
                else:
                    if not created_day_loaded:
                        created_day_loaded = True
                        try:
                            parsed = datetime.fromisoformat(
                                raw["created_at"].replace("Z", "+00:00")
                            )
                            if parsed.tzinfo is not None:
                                created_day = parsed.astimezone(UTC).date().isoformat()
                        except ValueError:
                            created_day = None
                    if created_day is None:
                        continue
                    day_iso = created_day
                allowed_dates = active_keys[key]
                if allowed_dates is not None and day_iso not in allowed_dates:
                    continue
                collected.setdefault((key, day_iso), set()).add(artifact_id)
        return {pair: sorted(ids) for pair, ids in collected.items()}

    def list(self, *, limit: int = 100, scan_limit: int | None = None) -> list[StoredSnapshot]:
        """Return valid typed snapshots in manifest order.

        The latest pointer remains the only way to resolve the current state;
        this method is intentionally an audit/history read and never infers a
        current snapshot from filesystem mtimes.
        """

        if limit <= 0:
            return []
        snapshots: list[StoredSnapshot] = []
        if not self.snapshots_root.is_dir():
            return snapshots
        directories = (
            path
            for path in self.snapshots_root.iterdir()
            if not path.name.startswith(".") and path.is_dir()
        )
        if scan_limit is not None:
            directories = iter(nlargest(scan_limit, directories, key=lambda path: path.name))
        for directory in directories:
            try:
                snapshots.append(self.load(directory.name, verify_artifacts=False))
            except (FileNotFoundError, SnapshotIntegrityError):
                continue
        snapshots.sort(key=lambda item: item.manifest.created_at, reverse=True)
        return snapshots[:limit]

    def latest(self, *, verify_artifacts: bool = True) -> StoredSnapshot | None:
        if not self.latest_path.is_file():
            return None
        try:
            pointer = json.loads(self.latest_path.read_text(encoding="utf-8"))
            run_id = str(pointer["run_id"])
            expected = str(pointer["manifest_sha256"])
            snapshot = self.load(run_id, verify_artifacts=verify_artifacts)
            actual = hashlib.sha256(
                _canonical_json(snapshot.manifest.model_dump(mode="json", by_alias=False))
            ).hexdigest()
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise SnapshotIntegrityError("invalid latest snapshot pointer") from exc
        if actual != expected:
            raise SnapshotIntegrityError(f"snapshot manifest digest mismatch: {run_id}")
        return snapshot


__all__ = ["SnapshotIntegrityError", "SnapshotStore", "StoredSnapshot"]
