# ADR-0121: Publish source-bound assistant research slices for held and watchlist securities

## Status

Accepted

## Context

Whole-market research snapshots (`research/market_snapshot.json`, `research/technical.json`, `research/financials.json`, `research/fundamentals.json`, `research/analyst.json`, `research/valuation.json`, `research/options.json`, `research/earnings.json`, and `research/security_news.json`) store hundreds of securities together. Reading multi-megabyte JSON batches on every MaxAI single-security or calendar/event tool call dominates cold and warm tool latency, even though routine assistant queries target held positions, watchlist tickers, and the published research-news universe.

Generating per-ticker slices for the entire market universe would bloat snapshot manifests with thousands of entries and slow every publication. At the same time, assistant tools must stay byte-for-byte consistent with whole-artifact reads, remain compatible with older snapshots that lack slices, and never serve stale or tampered slice data silently.

## Decision

- Derive assistant-only research slices inside `TypedPublishSnapshotStage` ([`research_stages.py`](../../hub/backend/src/trading_max/application/research_stages.py)) via [`assistant_projection.py`](../../hub/backend/src/trading_max/research/assistant_projection.py) under the isolated `assistant/research/` key prefix so `ResearchLedger.status()` freshness scans over `research/` remain unaffected:
  - `assistant/research/tickers/<TICKER>.json`: mini-batch slices for held positions (preferring verified intraday broker positions over snapshot positions, including LSE/US broker-ticker resolution) and `watchlist.json` tickers only, keeping source dataset shapes while omitting `price_series` and private valuation assumptions.
  - `assistant/research/events.json`: compact event datasets covering held, watchlist, and published `research_symbols` tickers (retaining `financials.evidence` without full statements) plus whole-market `canonical_article_references`.
  - `assistant/research/index.json`: versioned manifest index recording the exact SHA-256 artifact IDs of all present `SLICE_SOURCE_KEYS`, the events slice ID, and the per-ticker slice ID map.
- Skip slice regeneration when source artifact IDs, target ticker set, and referenced slice IDs are unchanged (such as non-research intraday refreshes). When sources or targets change, replace the `assistant/research/*` reference set atomically and remove stale slice references while relying on CAS deduplication for unchanged ticker slices.
- Read slices on demand in `read_research_lens`, `research_earnings`, `read_valuation_evidence`, `news_and_events`, and `upcoming_events` (tuned profile). Tickers absent from the slice index (or event queries whose resolved symbols are not fully covered by `events.json`) fall back to reading the full source artifacts. Legacy snapshots lacking `assistant/research/index.json` also fall back to the original read path.
- Verify on every slice read that `index.json` matches every `SLICE_SOURCE_KEYS` SHA-256 in the snapshot manifest, that referenced slice IDs match the manifest, and that slice envelopes parse with the expected version and structure. Any corruption or source mismatch raises `ArtifactIntegrityError`, surfaced by assistant tools as `artifact_integrity_error`.

## Consequences

- Routine MaxAI queries against held and watchlist securities read kilobyte-scale CAS slices instead of multi-megabyte market artifacts, while keeping manifest growth proportional to held and watchlist counts rather than the full market universe.
- Queries against unlisted market securities still return identical results via transparent fallback without backfilling historical snapshots or changing any public API schema.
- Covered by [`hub/backend/tests/unit/test_assistant_projection.py`](../../hub/backend/tests/unit/test_assistant_projection.py) and [`hub/api/tests/test_assistant_research_slices.py`](../../hub/api/tests/test_assistant_research_slices.py).
