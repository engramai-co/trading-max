# ADR-0121: Publish source-bound assistant research slices for held and watchlist securities

## Status

Accepted

## Context

Whole-market research snapshots (`research/market_snapshot.json`, `research/technical.json`, `research/financials.json`, `research/fundamentals.json`, `research/analyst.json`, `research/valuation.json`, `research/options.json`, and `research/earnings.json`) store hundreds of securities together. Reading multi-megabyte JSON batches on every MaxAI single-security tool call dominates cold and warm tool latency, even though routine assistant queries target held positions and watchlist tickers.

Generating per-ticker slices for the entire market universe would bloat snapshot manifests with thousands of entries and slow every publication. At the same time, assistant tools must stay byte-for-byte consistent with whole-artifact reads, remain compatible with older snapshots that lack slices, and never serve stale or tampered slice data silently.

## Decision

- Derive assistant-only research slices inside `TypedPublishSnapshotStage` ([`research_stages.py`](../../hub/backend/src/trading_max/application/research_stages.py)) via [`assistant_projection.py`](../../hub/backend/src/trading_max/research/assistant_projection.py) under the isolated `assistant/research/` key prefix so `ResearchLedger.status()` freshness scans over `research/` remain unaffected:
  - `assistant/research/tickers/<TICKER>.json`: mini-batch slices for held positions (preferring verified intraday broker positions over snapshot positions, including LSE/US broker-ticker resolution) and `watchlist.json` tickers only, keeping source dataset shapes while omitting `price_series` and private valuation assumptions.
  - `assistant/research/index.json`: versioned manifest index recording the exact SHA-256 artifact IDs of all present `SLICE_SOURCE_KEYS` and the per-ticker slice ID map. Any legacy `events` field in older indexes is ignored, and any legacy `assistant/research/events.json` artifact is left unread.
- Skip slice regeneration when source artifact IDs, target ticker set, and referenced slice IDs are unchanged (such as non-research intraday refreshes). When sources or targets change, replace the `assistant/research/*` reference set atomically and remove stale slice references while relying on CAS deduplication for unchanged ticker slices.
- Read slices on demand in `read_research_lens`, `research_earnings`, and `read_valuation_evidence` (tuned profile). Tickers absent from the slice index fall back to reading the full source artifacts. Legacy snapshots lacking `assistant/research/index.json` also fall back to the original read path. The shared events slice (`assistant/research/events.json`) was measured larger than the source artifacts on real data and was reverted; `news_and_events` and `upcoming_events` read the source artifacts directly.
- Verify on every slice read that `index.json` matches every `SLICE_SOURCE_KEYS` SHA-256 in the snapshot manifest, that referenced slice IDs match the manifest, and that slice envelopes parse with the expected version and structure. Any corruption or source mismatch raises `ArtifactIntegrityError`, surfaced by assistant tools as `artifact_integrity_error`.

## Consequences

- Routine MaxAI queries against held and watchlist securities read kilobyte-scale CAS slices instead of multi-megabyte market artifacts, while keeping manifest growth proportional to held and watchlist counts rather than the full market universe.
- Queries against unlisted market securities still return identical results via transparent fallback without backfilling historical snapshots or changing any public API schema.
- Covered by [`hub/backend/tests/unit/test_assistant_projection.py`](../../hub/backend/tests/unit/test_assistant_projection.py) and [`hub/api/tests/test_assistant_research_slices.py`](../../hub/api/tests/test_assistant_research_slices.py).
