# ADR-0112: MaxAI page-scoped tool menus, parameter bindings, read-cost caching, and error taxonomy

## Status

Accepted

## Context

Production MaxAI recordings showed 7 tool failures across 17 tool calls in 5 saved conversations, including 5 calendar timeouts (`upcoming_events` / `news_and_events`) and 1 research timeout (`read_research_lens`) hitting the 8-second tool cap. Root-cause analysis identified four compounding issues:

1. Calendar pagination rebuilt, hashed (`_published_row` SHA-256), and sorted the full event table on every page request, and unconditionally opened large `research/technical.json` and `research/fund_prices.json` files even when `pin_listing` was provided; 5 concurrent page calls serialized on disk reads and CPU until all 5 timed out.
2. Calling `read_research_lens` without an explicit `lens` scanned all 7 research files (~95.5 MB in production), causing cold reads after a refresh to exceed 8 seconds.
3. Every open chat turn exposed 23–25 tools regardless of active page, required the model to guess page-known parameters (`listing`, `published_series_id`, chart window dates, active `lens`, `scope`, `range`, `benchmark`), and re-read identical immutable snapshot files from disk within the same turn.
4. Tool failures collapsed distinct causes (`empty`, `unsupported`, `expired`, `integrity`, `timeout`) into generic `unavailable` messages, pagination with only `next_cursor` was marked `status="partial"`, and sibling `ArtifactIntegrityError` and `SnapshotIntegrityError` exceptions were not uniformly caught across listing and history helpers.

## Decision

1. **Direct bucketed calendar pagination and vectorized exchange calendars** (`hub/api/trading_max_api/agent/events.py`):
   - Replace per-day `cal.is_session()` loops with `cal.sessions_in_range(...)`, pre-filter dated rows to a 2-day padded window before constructing `_entry` objects, avoid reading `research/technical.json` and `research/fund_prices.json` when `pin_listing` is supplied, and group filtered events into `(local_date, utc_iso, kind)` buckets.
   - Deduplicate only colliding multi-entry buckets of non-unique kinds, sort distinct bucket keys, skip buckets before `cursor`, and compute SHA-256 `_published_row` only for buckets intersecting `[cursor, cursor + limit)`.
   - Memoize the lightweight bucket index and macro/article lookup tables inside the per-turn cache with single-flight coalescing so concurrent page calls share one index build.

2. **Index-first research lens discovery** (`hub/backend/src/trading_max/research/coverage.py`, `hub/backend/src/trading_max/application/research_stages.py`, `hub/api/trading_max_api/agent/tools.py`):
   - Emit per-ticker `lenses` alongside `datasets` in `research/coverage.json` during `TypedPublishSnapshotStage` at zero extra disk cost.
   - In tuned mode, `read_research_lens` with `lens=None` (or `discover=True`) reads only `research/coverage.json` (falling back to probing tiny `<= 512 KiB` unindexed fixtures only when no authoritative coverage index is present) and skips reading files whose coverage clock marks them `missing`, `failed`, `unsupported`, or `not_applicable`.

3. **Page-scoped initial menus (< 20 tools) with cross-page fallback and overridable page bindings** (`hub/api/trading_max_api/agent/tools.py`, `hub/api/trading_max_api/agent/deps.py`, `hub/api/trading_max_api/agent/service.py`, `apps/web/workspace/assistant/context.tsx`, `apps/web/workspace/assistant/turn-context.ts`, `apps/web/workspace/research*.tsx`):
   - Trim each of the 8 workspace pages' initial tool menu (`PAGE_TOOL_MENUS`) to strictly fewer than 20 tools (4–13 tools including page-scoped tools and `enable_page_tools`) and retain `enable_page_tools` so cross-page questions unlock target page tools mid-turn.
   - Suppress Pydantic AI 2.77.0's internal `data-tool-availability-delta` stream event in `_SanitizedEventStream` and strip `ToolAvailabilityDeltaPart` in `AssistantService.messages` projection while preserving it in SQLite so prompt-cache continuation stays intact without breaking saved turn pairing or changing the SSE wire contract.
   - Bind known page parameters (`scope`, `range`, `start`, `end`, `benchmark`, `ticker`, `listing`, `published_series_id`, `index_id`, `lens`, `horizon`, `habit`, focused `decision`) as overridable nullable defaults in `RoleToolset`; overriding a parent identifier (`ticker`, `index_id`, `range`) drops dependent defaults (`listing`, `published_series_id`, `start`, `end`) to prevent cross-entity contamination.
   - Merge active stock and index chart windows (`publishedSeriesId`, `start`, `end`, `range`, `snapshotId`) inside `AssistantProvider` (`context.tsx`) so page context flows cleanly without touching sidebar animation or progress components.

4. **Per-turn byte-bounded single-flight read-only cache** (`hub/api/trading_max_api/agent/cache.py`, `hub/api/trading_max_api/agent/roles.py`, `hub/api/trading_max_api/agent/deps.py`):
   - Wrap each turn's snapshot reader in `TurnSnapshotCache` (`RLock` + single-flight `_Inflight` coalescing + strict LRU eviction capped at `32 MiB`, skipping entries larger than `max_bytes`).
   - Keep `enabled=False` under `tool_profile="legacy"` for paired evaluation while recording physical store read counters; receipts remain bit-for-bit identical.

5. **Five-category error taxonomy, dual integrity exception handling, and pagination status separation** (`hub/api/trading_max_api/agent/tools.py`, `hub/api/trading_max_api/agent/insights.py`, `hub/api/trading_max_api/agent/research_tools.py`, `hub/api/trading_max_api/agent/runtime.py`, `hub/api/trading_max_api/routes/{events,insights}.py`, `apps/web/workspace/assistant/{figures,status-label}.ts`):
   - Classify non-ok tool outcomes into five fixed categories (`empty` / `tool_data_empty`, `unsupported` / `tool_operation_unsupported`, `expired` / `tool_selection_expired`, `integrity` / `tool_data_integrity_error`, `timeout` / `tool_timed_out`) via optional `quality.error_category` and `quality.error_code` fields.
   - Catch both `ArtifactIntegrityError` and `SnapshotIntegrityError` across snapshot reads, listing resolution (`selected_listing` / `pin_listing`), history replay, and `RoleToolset.call_tool`.
   - Preserve retryable timeout recovery (`ModelRetry` tagged `tool_timed_out:`) on initial attempts and return a structured `timeout` envelope when retries are exhausted.
   - Separate clean pagination from degraded quality: `_Read.page_slice` returns `status="ok"` when `next_cursor` is non-null and `issues` is empty, reserving `status="partial"` for actual quality issues or byte-limit truncation.

6. **Paired MaxAI-Bench evaluation** (`tools/assistant_eval_paired.py`, `tools/assistant_eval_chat.py`, `tools/evaluate_assistant.py`):
   - Keep `tool_profile="legacy"` alongside `"tuned"` and seal a 10-question bilingual held-out paraphrase suite (`mx15-paired-2026-12-08.v1`, strictly disjoint from frozen `dev` and `blind` splits) requiring `repeat >= 3` to verify zero quality regressions alongside menu-size and physical-read reductions.

## Consequences

- Single-page and 5-page concurrent calendar reads and large research cold reads stay far below the 8-second tool timeout with identical receipts.
- `contracts/openapi.json` and `apps/web/lib/api-schema.ts` expose optional `error_category` and `error_code` on `EventQuality` and `Quality`; the SSE event contract itself adds no new fields.
- Removing `tool_profile="legacy"` after real-model paired evaluation completes requires retiring paired legacy-arm comparisons in `tools/assistant_eval_paired.py`.
