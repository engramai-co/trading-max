"""Per-turn byte-bounded, single-flight read-only cache for immutable snapshots."""

from __future__ import annotations

import dataclasses
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, TypeVar

from pydantic import BaseModel

from ..models import SnapshotManifest

T = TypeVar("T")

DEFAULT_TURN_CACHE_MAX_BYTES = 32 * 1024 * 1024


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


def estimate_payload_bytes(value: Any, *, limit: int | None = None) -> int:
    """Estimate retained UTF-8 byte footprint without undercounting nested or structured values."""
    total = 0
    seen: set[int] = set()
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, bool):
            total += 5
        elif isinstance(item, (int, float)):
            total += 12
        elif isinstance(item, (date, datetime)):
            total += 32
        elif isinstance(item, str):
            total += len(item.encode("utf-8", errors="ignore")) + 2
        elif isinstance(item, (bytes, bytearray, memoryview)):
            total += len(item)
        elif isinstance(item, dict):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            total += 2
            for key, nested in item.items():
                total += len(str(key).encode("utf-8", errors="ignore")) + 4
                stack.append(nested)
        elif isinstance(item, (list, tuple, set, frozenset)):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            total += 2 + len(item)
            stack.extend(item)
        elif isinstance(item, BaseModel):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            total += 16
            for field_name in type(item).model_fields:
                total += len(field_name) + 4
                stack.append(getattr(item, field_name, None))
        elif dataclasses.is_dataclass(item) and not isinstance(item, type):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            total += 16
            for field_info in dataclasses.fields(item):
                total += len(field_info.name) + 4
                stack.append(getattr(item, field_info.name))
        elif hasattr(item, "__dict__"):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            total += 16
            stack.append(item.__dict__)
        else:
            total += 64
        if limit is not None and total > limit:
            return total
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
        self._local = threading.local()
        self._entries: OrderedDict[Hashable, tuple[Any, int]] = OrderedDict()
        self._deps: dict[Hashable, frozenset[Hashable]] = {}
        self._dependents: dict[Hashable, set[Hashable]] = {}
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
            self._deps.clear()
            self._dependents.clear()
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

    def _dep_stack(self) -> list[set[Hashable]]:
        stack = getattr(self._local, "dep_stack", None)
        if stack is None:
            stack = []
            self._local.dep_stack = stack
        return stack

    def _record_parent_dep(self, cache_key: Hashable) -> None:
        stack = self._dep_stack()
        if stack:
            stack[-1].add(cache_key)

    def _touch_with_deps_locked(self, cache_key: Hashable) -> None:
        visited: set[Hashable] = set()
        order: list[Hashable] = []

        def visit(key: Hashable) -> None:
            if key in visited or key not in self._entries:
                return
            visited.add(key)
            for dep in self._deps.get(key, ()):
                visit(dep)
            order.append(key)

        visit(cache_key)
        for key in order:
            self._entries.move_to_end(key)

    def _transitive_deps_locked(self, deps: Iterable[Hashable]) -> set[Hashable]:
        closure: set[Hashable] = set()
        stack = list(deps)
        while stack:
            key = stack.pop()
            if key in closure:
                continue
            closure.add(key)
            stack.extend(self._deps.get(key, ()))
        return closure

    def _evict_locked(self, cache_key: Hashable, *, count_eviction: bool) -> None:
        stack = [cache_key]
        while stack:
            target = stack.pop()
            removed = self._entries.pop(target, None)
            if removed is not None:
                self._current_bytes -= removed[1]
                if count_eviction:
                    self._evictions += 1
            for dep in self._deps.pop(target, ()):
                peers = self._dependents.get(dep)
                if peers is not None:
                    peers.discard(target)
                    if not peers:
                        del self._dependents[dep]
            children = self._dependents.pop(target, None)
            if children:
                stack.extend(children)

    def _get_or_load(
        self,
        cache_key: Hashable,
        loader: Callable[[], T],
        sizer: Callable[[T], int],
        *,
        count_physical: bool,
        depends_on: Iterable[Hashable] = (),
        track_deps: bool = False,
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
                self._touch_with_deps_locked(cache_key)
                self._hits += 1
                self._record_parent_dep(cache_key)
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
            self._record_parent_dep(cache_key)
            return pending.value

        recorded: set[Hashable] = set()
        stack = self._dep_stack()
        if track_deps:
            stack.append(recorded)
        try:
            value = loader()
            entry_bytes = max(int(sizer(value)), 1)
        except BaseException as exc:
            if track_deps:
                stack.pop()
            with self._lock:
                pending.error = exc
                self._inflight.pop(cache_key, None)
                pending.event.set()
            raise
        if track_deps:
            stack.pop()

        combined_deps = frozenset(depends_on) | frozenset(recorded)
        with self._lock:
            pending.value = value
            pending.has_value = True
            self._store_locked(cache_key, value, entry_bytes, combined_deps)
            self._inflight.pop(cache_key, None)
            pending.event.set()
        self._record_parent_dep(cache_key)
        return value

    def _store_locked(
        self,
        cache_key: Hashable,
        value: Any,
        entry_bytes: int,
        deps: frozenset[Hashable] = frozenset(),
    ) -> None:
        clean_deps = deps - {cache_key}
        if entry_bytes > self._max_bytes:
            self._skipped_oversized += 1
            return
        if any(dep not in self._entries for dep in clean_deps):
            self._skipped_oversized += 1
            return
        protected = self._transitive_deps_locked(clean_deps)
        protected.add(cache_key)
        existing_bytes = self._entries[cache_key][1] if cache_key in self._entries else 0
        needed = self._current_bytes - existing_bytes + entry_bytes - self._max_bytes
        if needed > 0:
            evictable_bytes = sum(
                size for key, (_, size) in self._entries.items() if key not in protected
            )
            if evictable_bytes < needed:
                self._skipped_oversized += 1
                return
            while self._current_bytes - existing_bytes + entry_bytes > self._max_bytes:
                oldest = next(
                    (key for key in self._entries if key not in protected),
                    None,
                )
                if oldest is None:
                    self._skipped_oversized += 1
                    return
                self._evict_locked(oldest, count_eviction=True)
        previous = self._entries.pop(cache_key, None)
        if previous is not None:
            self._current_bytes -= previous[1]
            for old_dep in self._deps.pop(cache_key, ()):
                peers = self._dependents.get(old_dep)
                if peers is not None:
                    peers.discard(cache_key)
                    if not peers:
                        del self._dependents[old_dep]
        self._entries[cache_key] = (value, entry_bytes)
        self._current_bytes += entry_bytes
        if clean_deps:
            self._deps[cache_key] = clean_deps
            for dep in clean_deps:
                self._dependents.setdefault(dep, set()).add(cache_key)

    def load_manifest(self, run_id: str, *, require_retained: bool = False) -> SnapshotManifest:
        def load() -> SnapshotManifest:
            manifest = self._store.load_manifest(run_id, require_retained=require_retained)
            self.register_manifest(manifest)
            return manifest

        return self._get_or_load(
            ("manifest", run_id, require_retained),
            load,
            lambda m: estimate_payload_bytes(m, limit=self._max_bytes),
            count_physical=False,
        )

    def attribution_days(self, start: date | None, stop: date) -> dict[date, dict | None]:
        return self.derived(
            ("attribution_days", start, stop), lambda: self._store.attribution_days(start, stop)
        )

    def read_json(self, run_id: str, key: str) -> dict:
        def size_of(payload: dict) -> int:
            known = self._artifact_sizes.get((run_id, key))
            return (
                known
                if known is not None and known > 0
                else estimate_payload_bytes(payload, limit=self._max_bytes)
            )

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
        depends_on: Iterable[Hashable] = (),
    ) -> T:
        """Memoize a turn-scoped derived read-only projection within the same byte cap."""
        return self._get_or_load(
            ("derived", cache_key),
            compute,
            lambda val: estimate_payload_bytes(val, limit=self._max_bytes),
            count_physical=False,
            depends_on=depends_on,
            track_deps=True,
        )


def turn_cache(store: Any) -> TurnSnapshotCache | None:
    return store if isinstance(store, TurnSnapshotCache) else None
