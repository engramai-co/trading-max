"""Per-turn byte-bounded, single-flight read-only cache for immutable snapshots."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any, TypeVar

from ..models import SnapshotManifest

T = TypeVar("T")

DEFAULT_TURN_CACHE_MAX_BYTES = 32 * 1024 * 1024
_ESTIMATE_NODE_CAP = 50_000


@dataclass(frozen=True, slots=True)
class TurnCacheStats:
    """Read-only accounting counters for a single turn's cache."""

    hits: int
    misses: int
    evictions: int
    skipped_oversized: int
    physical_reads: int
    current_bytes: int
    max_bytes: int


class _Inflight:
    __slots__ = ("error", "event", "has_value", "value")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None
        self.has_value = False


def estimate_payload_bytes(value: Any) -> int:
    """Estimate UTF-8 JSON payload size without serializing large objects."""
    total = 0
    nodes = 0
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        nodes += 1
        if nodes > _ESTIMATE_NODE_CAP:
            return total + len(stack) * 64
        if item is None or isinstance(item, bool):
            total += 5
        elif isinstance(item, (int, float)):
            total += 12
        elif isinstance(item, str):
            total += len(item.encode("utf-8", errors="ignore")) + 2
        elif isinstance(item, bytes):
            total += len(item)
        elif isinstance(item, dict):
            total += 2
            for key, nested in item.items():
                total += len(str(key).encode("utf-8", errors="ignore")) + 4
                stack.append(nested)
        elif isinstance(item, (list, tuple, set, frozenset)):
            total += 2 + len(item)
            stack.extend(item)
        else:
            total += 64
    return max(total, 1)


class TurnSnapshotCache:
    """Reuse immutable snapshot artifacts within one turn under a strict byte cap."""

    def __init__(
        self,
        store: Any,
        *,
        manifest: SnapshotManifest | None = None,
        max_bytes: int = DEFAULT_TURN_CACHE_MAX_BYTES,
        enabled: bool = True,
    ) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        self._store = store
        self._max_bytes = max_bytes
        self._enabled = enabled
        self._lock = threading.RLock()
        self._entries: OrderedDict[Hashable, tuple[Any, int]] = OrderedDict()
        self._inflight: dict[Hashable, _Inflight] = {}
        self._artifact_sizes: dict[tuple[str, str], int] = {}
        self._current_bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._skipped_oversized = 0
        self._physical_reads = 0
        if manifest is not None:
            self.register_manifest(manifest)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def unwrap(self) -> Any:
        return self._store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._current_bytes = 0

    def register_manifest(self, manifest: SnapshotManifest) -> None:
        with self._lock:
            for ref in manifest.artifacts:
                if ref.size_bytes > 0:
                    self._artifact_sizes[(manifest.run_id, ref.key)] = ref.size_bytes

    def stats(self) -> TurnCacheStats:
        with self._lock:
            return TurnCacheStats(
                hits=self._hits,
                misses=self._misses,
                evictions=self._evictions,
                skipped_oversized=self._skipped_oversized,
                physical_reads=self._physical_reads,
                current_bytes=self._current_bytes,
                max_bytes=self._max_bytes,
            )

    def _get_or_load(
        self,
        cache_key: Hashable,
        loader: Callable[[], T],
        sizer: Callable[[T], int],
        *,
        count_physical: bool,
    ) -> T:
        if not self._enabled:
            with self._lock:
                self._misses += 1
                if count_physical:
                    self._physical_reads += 1
            return loader()

        with self._lock:
            cached = self._entries.get(cache_key)
            if cached is not None:
                self._entries.move_to_end(cache_key)
                self._hits += 1
                return cached[0]
            pending = self._inflight.get(cache_key)
            if pending is None:
                pending = _Inflight()
                self._inflight[cache_key] = pending
                owner = True
                self._misses += 1
                if count_physical:
                    self._physical_reads += 1
            else:
                owner = False

        if not owner:
            pending.event.wait()
            if pending.error is not None:
                raise pending.error
            with self._lock:
                self._hits += 1
            return pending.value

        try:
            value = loader()
            entry_bytes = max(int(sizer(value)), 1)
        except BaseException as exc:
            with self._lock:
                pending.error = exc
                self._inflight.pop(cache_key, None)
                pending.event.set()
            raise

        with self._lock:
            pending.value = value
            pending.has_value = True
            self._store_locked(cache_key, value, entry_bytes)
            self._inflight.pop(cache_key, None)
            pending.event.set()
        return value

    def _store_locked(self, cache_key: Hashable, value: Any, entry_bytes: int) -> None:
        if entry_bytes > self._max_bytes:
            self._skipped_oversized += 1
            return
        previous = self._entries.pop(cache_key, None)
        if previous is not None:
            self._current_bytes -= previous[1]
        while self._entries and self._current_bytes + entry_bytes > self._max_bytes:
            _, (_, evicted_bytes) = self._entries.popitem(last=False)
            self._current_bytes -= evicted_bytes
            self._evictions += 1
        self._entries[cache_key] = (value, entry_bytes)
        self._current_bytes += entry_bytes

    def load_manifest(self, run_id: str, *, require_retained: bool = False) -> SnapshotManifest:
        def load() -> SnapshotManifest:
            manifest = self._store.load_manifest(run_id, require_retained=require_retained)
            self.register_manifest(manifest)
            return manifest

        return self._get_or_load(
            ("manifest", run_id, require_retained),
            load,
            lambda m: max(len(m.artifacts) * 256, 512),
            count_physical=False,
        )

    def read_json(self, run_id: str, key: str) -> dict:
        def size_of(payload: dict) -> int:
            known = self._artifact_sizes.get((run_id, key))
            return known if known is not None and known > 0 else estimate_payload_bytes(payload)

        return self._get_or_load(
            ("json", run_id, key),
            lambda: self._store.read_json(run_id, key),
            size_of,
            count_physical=True,
        )

    def read_text(self, run_id: str, key: str) -> str:
        return self._get_or_load(
            ("text", run_id, key),
            lambda: self._store.read_text(run_id, key),
            lambda text: len(text.encode("utf-8")),
            count_physical=True,
        )

    def derived(
        self,
        cache_key: Hashable,
        compute: Callable[[], T],
        *,
        size_bytes: int | None = None,
    ) -> T:
        """Memoize a turn-scoped derived read-only projection within the same byte cap."""
        return self._get_or_load(
            ("derived", cache_key),
            compute,
            (lambda _val: size_bytes) if size_bytes is not None else estimate_payload_bytes,
            count_physical=False,
        )


def turn_cache(store: Any) -> TurnSnapshotCache | None:
    return store if isinstance(store, TurnSnapshotCache) else None
