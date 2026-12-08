# ADR-0116: MaxAI page-scoped tool menus, parameter bindings, read-cost caching, and error taxonomy

## Status

Accepted

## Context

Production MaxAI recordings showed 7 tool failures across 17 tool calls in 5 saved conversations, including 5 calendar timeouts (`upcoming_events` / `news_and_events`) and 1 research timeout (`read_research_lens`) hitting the 8-second tool cap. Root-cause analysis identified four compounding issues:

1. Calendar pagination rebuilt, hashed (`_published_row` SHA-256), and sorted the full event table on every page request, and production listing resolution (`ResearchLedger.pin_listing`) opened large `research/technical.json` and `research/fundamentals.json` files; 5 concurrent page calls serialized on disk reads and CPU until all 5 timed out.
2. Calling `read_research_lens` without an explicit `lens` scanned all 7 research files (~95.5 MB in production), and even index-only discovery still triggered large-file reads inside `ResearchLedger.pin_listing` unless listing venue metadata was indexed alongside coverage clocks.
3. Every open chat turn exposed 23–25 tools regardless of active page, required the model to guess page-known parameters (`listing`, `published_series_id`, chart window dates, active `lens`, `scope`, `range`, `benchmark`), and re-read identical immutable snapshot files from disk within the same turn.
4. Tool failures collapsed distinct causes (`empty`, `unsupported`, `expired`, `integrity`, `timeout`) into generic `unavailable` messages, pagination with only `next_cursor` was marked `status="partial"`, sibling `ArtifactIntegrityError` and `SnapshotIntegrityError` exceptions were not uniformly propagated across listing, chart-headline, and history helpers, and fallback receipts needed effective argument/scope identity to avoid frontend citation disambiguation drops.

## Decision

1. **Direct bucketed calendar pagination and vectorized exchange calendars** (`hub/api/trading_max_api/agent/events.py`):
   - Replace per-day `cal.is_session()` loops with `cal.sessions_in_range(...)`, pre-filter non-news dated rows to a 2-day padded window clamped to `[date.min, date.max]`, deduplicate historical news into canonical stories and dates before applying the requested date window so pagination and receipts match legacy identically, and group filtered events into `(local_date, utc_iso, kind)` buckets.
   - Deduplicate only colliding multi-entry buckets of non-unique kinds, sort distinct bucket keys, skip buckets before `cursor`, and compute SHA-256 `_published_row` only for buckets intersecting `[cursor, cursor + limit)`.
   - Use lightweight listing pinning via `research/coverage.json` (`selected_listing(..., light=True)`) and memoize offset-only row/macro tables and the bucket index inside the per-turn cache with single-flight coalescing so concurrent page calls share one index build.

2. **Index-first research lens discovery, lightweight listing pinning, and per-dataset venue parity** (`hub/backend/src/trading_max/research/coverage.py`, `hub/backend/src/trading_max/application/research_stages.py`, `hub/api/trading_max_api/research.py`, `hub/api/trading_max_api/agent/tools.py`):
   - Emit `indexVersion: 2` in `research/coverage.json` during `TypedPublishSnapshotStage` (preserving `research-coverage-v1` compatibility) with per-ticker `lenses`, per-dataset `datasetLenses` and compact `datasetVenues` stubs, and compact `listingSources` (`technicalOrder`, `market`, `fundPrices`, `fundPriceDirectory`).
   - Support lightweight listing pinning in `ResearchLedger.pin_listing(..., light=True, store=...)` so tuned `read_research_lens` and calendar reads resolve listing identity and venue claims from `research/coverage.json` (plus small present account/fund artifacts when applicable) without opening large research payloads, falling back to full `pin_listing` on older unindexed snapshots.
   - Share one per-dataset coverage resolver (`_resolve_dataset_coverage`) across lens discovery and explicit lens reading so both apply identical verified alias fallback (`PinnedListing.feed_row`) and venue conflict checks (`PinnedListing.event_row`) per dataset without dropping legacy-alias views or conflating cross-venue symbols.

3. **Page-scoped initial menus (< 20 tools), cross-page unlock, and overridable page bindings** (`hub/api/trading_max_api/agent/tools.py`, `hub/api/trading_max_api/agent/deps.py`, `hub/api/trading_max_api/agent/service.py`, `hub/api/trading_max_api/agent/{market_roles,exposure_role,diagnosis_role}.py`, `apps/web/workspace/assistant/{context.tsx,turn-context.ts,evidence.ts}`, `apps/web/workspace/research*.tsx`):
   - Trim each of the 8 workspace pages' initial tool menu (`PAGE_TOOL_MENUS`) to strictly fewer than 20 tools (4–13 tools including page-scoped tools and `enable_page_tools`).
   - When `enable_page_tools` unlocks a target page (or `"all"`), lazily bind `page_sources` onto `TurnState`, expose both general tools and authorized target-page `PAGE_TOOLS` (preserving account scope, observation-timestamp, and publication checks), report `missing_selection_context`, and return explicit missing-context retries if cross-page tools are called without required selection identifiers.
   - Suppress Pydantic AI 2.77.0's internal `data-tool-availability-delta` stream event in `_SanitizedEventStream` and strip `ToolAvailabilityDeltaPart` in `AssistantService.messages` projection while preserving it in SQLite so prompt-cache continuation stays intact without breaking saved turn pairing or changing the outer SSE event types.
   - Bind known page parameters (`scope`, `range`, `start`, `end`, `benchmark`, `ticker`, `listing`, `published_series_id`, `index_id`, `lens`, `horizon`, `habit`, focused `decision`) as overridable nullable defaults in `RoleToolset`. Overriding `scope` clears dependent trade filters (`ticker`, `decision_date`, `side`, `ordinal`), overriding `ticker` clears dependent listing/chart/trade filters, and overriding any trade identity member or `since` clears the remaining focused decision defaults so another account's or security's trade is never silently queried.
   - Merge active stock and index chart windows (`publishedSeriesId`, `start`, `end`, `range`, `snapshotId`) inside `AssistantProvider` (`context.tsx`) without touching sidebar animation or progress components.

4. **Per-turn byte-bounded single-flight read-only cache** (`hub/api/trading_max_api/agent/cache.py`, `hub/api/trading_max_api/agent/roles.py`, `hub/api/trading_max_api/agent/deps.py`):
   - Wrap each turn's snapshot reader in `TurnSnapshotCache` (`RLock` + single-flight `_Inflight` coalescing + strict LRU eviction capped at `32 MiB`, skipping entries larger than `max_bytes`).
   - Bill derived entries by actual retained content via `estimate_payload_bytes` (traversing dicts, sequences, dataclasses, and Pydantic models without caller-supplied byte overrides), keep lookup indexes offset-only, link derived entries to their backing artifact keys, reject derived entries whose backing data did not fit in cache, and cascade eviction of derived entries together with their backing artifacts.
   - Keep `enabled=False` under `tool_profile="legacy"` for paired evaluation while recording store read counters; receipts remain bit-for-bit identical.

5. **Five-category error taxonomy, error propagation, non-colliding fallback receipts, and pagination status separation** (`hub/api/trading_max_api/agent/{tools,insights,research_tools,runtime,deps}.py`, `hub/api/trading_max_api/routes/{events,insights}.py`, `apps/web/workspace/assistant/{figures,status-label}.ts`):
   - Classify non-ok tool outcomes into five fixed categories (`empty` / `tool_data_empty`, `unsupported` / `tool_operation_unsupported`, `expired` / `tool_selection_expired`, `integrity` / `tool_data_integrity_error`, `timeout` / `tool_timed_out`) via optional `quality.error_category` and `quality.error_code` fields.
   - Propagate `ArtifactIntegrityError`, `SnapshotIntegrityError`, and chart expiration errors (with `sources`) through `displayed_price_series` and `research_headline` rather than masking them as `headline_outside_selected_moment / tool_data_empty`.
   - Build `RoleToolset.call_tool` fallback receipts for integrity and timeout failures from effective tool arguments, resolved scope, snapshot ID, and reason (plus consistent `bound_arguments`) so distinct calls never collide on `evidence_id`.
   - Preserve retryable timeout recovery (`ModelRetry` tagged `tool_timed_out:`) on initial attempts and return a structured `timeout` envelope when retries are exhausted.
   - Separate clean pagination from degraded quality: `_Read.page_slice` returns `status="ok"` when `next_cursor` is non-null and `issues` is empty, reserving `status="partial"` for actual quality issues or byte-limit truncation.

6. **Paired MaxAI-Bench evaluation with authoritative seals and baseline legacy control arm** (`tools/assistant_eval_paired.py`, `tools/assistant_eval_chat.py`, `tools/evaluate_assistant.py`):
   - Seal a 10-question bilingual held-out paraphrase suite (`mx15-paired-2026-12-08.v1`, strictly disjoint from frozen `dev` and `blind` splits) requiring `repeat >= 3`, recording authoritative full-suite count/seal alongside selected case IDs/digest and separating `subset_trial_passed` from `full_eval_passed`.
   - Restore baseline behavior on `tool_profile="legacy"`: full menus without `enable_page_tools`, baseline `read_research_lens` schema without `discover`, baseline read-before-clock order, full listing pinning, uncached reads, and baseline visible prompt context without page `listing` or research chart window dates.

## Consequences

- Single-page and 5-page concurrent calendar reads and large research cold reads stay well below the 8-second tool timeout in local production-dependency benchmarks with honest bottom-layer read counts; post-deploy staged timing on the production host remains required to verify live host latency.
- `contracts/openapi.json` and `apps/web/lib/api-schema.ts` expose optional `error_category` and `error_code` on `EventQuality` and `Quality`; outer SSE chunk types stay unchanged while tool outputs may carry optional `quality.error_category`, `quality.error_code`, and `bound_arguments`.
- Removing `tool_profile="legacy"` after real-model paired evaluation completes requires retiring paired legacy-arm comparisons in `tools/assistant_eval_paired.py`.
