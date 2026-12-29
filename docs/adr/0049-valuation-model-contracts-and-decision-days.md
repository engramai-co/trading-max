# ADR-0049: Valuation Model Baseline Provenance, Data Versions, Decision Days, and Read-Only Evidence Checks

## Status

Proposed

## Context

Valuation preview endpoints, residual-income calculators, estimate-history readers, and decision-review lookups balance numerical stability, wire compatibility for frozen clients, uninterrupted editing during live price refreshes, timezone consistency across broker trades, and strict read-only verification over WAL-mode SQLite databases.

## Decision

1. **Residual-income numerical baseline (`f01c32af` / `v1.57.1`):** The 12-decimal golden outputs (`valueRange` and `valueRange10`) in `test_residual_period_and_roe_ignore_revenue_in_batch_desk_and_evidence` record the published annual and TTM outputs before reordering the calculation to sum discounted dividends and the terminal price, enforcing backward numerical equivalence within `1e-12`.
2. The **V1 valuation-preview schema** remains frozen at `3d152ecb` (`v1.53.0`). The [V1 contract test](../../hub/api/tests/test_research_model_routes.py#L381-L433) validates both GET and POST responses against the [published schema](../../hub/api/tests/fixtures/valuation-preview-v1-schema.json). [V1](../../hub/api/trading_max_api/routes/research.py#L100-L121) returns HTTP 422 for families other than cash flow, empty scenarios or a starting margin outside [−1, 1]. Use V2 for family-aware previews. [Saving a model](../../hub/api/trading_max_api/research_journal.py#L92-L95) requires explicit `family` and `formulaVersion` even for a five-input worksheet.
3. **Broker spot refreshes preserve `basis.dataVersion`:** Intraday broker spot price updates intentionally do not bump `basis.dataVersion` on valuation previews, so users editing valuation assumptions do not have in-progress saves invalidated by live ticks (`test_valuation_preview_prices_held_securities_at_the_broker_price`).
4. **Decision days** follow the broker's UTC trade day. [`models/as-of?day=YYYY-MM-DD`](../../hub/api/trading_max_api/routes/valuation_notices.py#L128-L141) selects the newest version with scenarios saved strictly before the next UTC midnight ([decision-day test](../../hub/api/tests/test_valuation_notices.py#L266)).
5. **Read-only evidence checks** allow shared-memory read marks to change in [SQLite WAL mode](../../hub/backend/src/trading_max/infrastructure/sqlite.py). The [estimate history test](../../hub/api/tests/test_valuation_evidence.py#L552) checks [`EstimateHistory.valuation_window`](../../hub/backend/src/trading_max/research/estimate_history.py) in three ways.
   - [`durable_bytes()`](../../hub/api/tests/test_valuation_evidence.py#L583) compares the database, WAL and snapshot artifacts byte for byte before and after the read. It excludes only `*-shm` files.
   - SQLite trace verification (`connection.set_trace_callback`) asserting exactly one statement executes and starts with `SELECT`.
   - Write-path denial monkeypatches (`Path.write_bytes`, `Path.write_text`, `ArtifactStore.publish_typed`, `EstimateHistory.append`, `EstimateHistory.recover`, `SqliteDatabase.transaction`) that fail immediately if called.

## Consequences

- Refactoring residual-income algebra cannot silently introduce drift beyond `1e-12`.
- In-progress valuation drafts stay saveable across intraday spot ticks without weakening optimistic concurrency on underlying fundamentals or snapshot revisions.
- Callers comparing decision dates against exchange-local earnings dates must convert rather than assuming shared timezone semantics.
- Read-only valuation evidence tests tolerate volatile SQLite WAL-index (`-shm`) coordination marks while still failing on any change to `.sqlite`, `-wal`, or snapshot files, any non-`SELECT` SQL statement, or any call into application write paths.
- References: [test_valuation_evidence.py](../../hub/api/tests/test_valuation_evidence.py), [test_research_model_routes.py](../../hub/api/tests/test_research_model_routes.py), [test_valuation_notices.py](../../hub/api/tests/test_valuation_notices.py), [valuation-preview-v1-schema.json](../../hub/api/tests/fixtures/valuation-preview-v1-schema.json), [sqlite.py](../../hub/backend/src/trading_max/infrastructure/sqlite.py), [estimate_history.py](../../hub/backend/src/trading_max/research/estimate_history.py).
