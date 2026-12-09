# ADR-0120: Verify JSON artifact digests once per file stamp per store

## Status

Accepted

## Context

On real Hub state, large content-addressed JSON snapshots (`research/market_snapshot.json` ~66 MB, `research/technical.json` ~45 MB, `research/financials.json` ~25 MB, `research/options.json` ~21 MB, `account/nav/valuation_history.json` ~20 MB) dominate MaxAI tool latency.

Previously, `ContentAddressedArtifactStore.get_json()` ([`artifacts.py`](../../hub/backend/src/trading_max/infrastructure/artifacts.py)) parsed the JSON envelope, re-encoded the canonical identity (`_canonical_json`), and recomputed SHA-256 on every read. Measurements on a 60.6 MB synthetic market snapshot show canonical re-encoding (~525 ms) and SHA-256 (~18 ms) account for ~68% of the ~800 ms read cost, while `json.loads` takes ~253 ms.

Content-addressed artifacts under `artifacts/sha256/<artifact_id>` are written atomically and treated as immutable once published.

## Decision

- Maintain a bounded, thread-safe in-memory verification cache on `ContentAddressedArtifactStore` (`self._verified_json: SingleFlightCache[tuple, bool] = SingleFlightCache(1024)`), storing only a boolean sentinel — never the parsed payload object.
- Key entries by `stamp_for(artifact_id)`, which binds `artifact_id` to the physical file revision `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` of the loose file or object pack, the pack index stamp, any `.meta.json` sidecar stamp, and the stamps of all referenced history/JSON chunks.
- Sample `stamp_before` before `content_bytes()` and `stamp_after` immediately after `content_bytes()`. Every `get_json()` call still decodes storage representations, parses JSON, validates `ArtifactRef`, and checks `isinstance(payload, dict)`, `ref.artifact_id == artifact_id`, and `ref.sha256 == artifact_id`.
- Only when `stamp_before is not None and stamp_after == stamp_before` does `get_json()` consult `self._verified_json` to skip `_canonical_json` and SHA-256 on repeat reads (and coalesce concurrent first-read verifications for the same stamp). When a stamp cannot be obtained or changes mid-read, `get_json()` runs full digest verification unconditionally without caching.
- Failed verifications (`ArtifactIntegrityError`) are never cached. Write paths (`put_json`), snapshot formats, and tool code remain unchanged.
- Chunked artifacts (those with a storage descriptor) keep full digest verification on every read: stamping them walks every chunk, which costs more than the check it would skip.

## Consequences

- Within a long-lived Hub process (`app.py`, `worker_main.py`), repeat reads of unchanged large JSON artifacts skip canonical re-encoding and SHA-256 while continuing to return freshly parsed, unshared dicts with no retained payload memory.
- Any atomic replacement, in-place write that changes file metadata, or chunk/pack modification produces a new stamp and triggers full digest re-verification; corrupted, malformed, or wrong-identity envelopes still raise `ArtifactIntegrityError`.
- Trade-off: silent storage corruption or an in-place modification that somehow preserves `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` identically while an entry remains in the 1,024-entry LRU will not trigger SHA-256 re-verification until eviction or process restart. Structural JSON corruption, schema violations, and `ref.artifact_id` / `ref.sha256` mismatches are still rejected on every read.
- Covered by [`hub/backend/tests/unit/test_artifacts.py`](../../hub/backend/tests/unit/test_artifacts.py).
