# ADR-0049: Valuation Model Baseline Provenance, Data Versions, Decision Days, and Read-Only Evidence Checks

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Valuation preview endpoints, residual-income calculators, estimate-history readers, and decision-review lookups balance numerical stability, wire compatibility for frozen clients, uninterrupted editing during live price refreshes, timezone consistency across broker trades, and strict read-only verification over WAL-mode SQLite databases.

## Decision

1. **Residual-income numerical baseline (`f01c32af` / `v1.57.1`):** The 12-decimal golden outputs (`valueRange` and `valueRange10`) in `test_residual_period_and_roe_ignore_revenue_in_batch_desk_and_evidence` record the published annual and TTM outputs before reordering the calculation to sum discounted dividends and the terminal price, enforcing backward numerical equivalence within `1e-12`.
2. **Frozen V1 valuation-preview schema (`3d152ecb` / `v1.53.0`):** [valuation-preview-v1-schema.json](../../hub/api/tests/fixtures/valuation-preview-v1-schema.json) captures the frozen `/v1/research/{ticker}/valuation-preview` response contract published at commit `3d152ecb` (`v1.53.0`). Saving a model requires explicit `family` and `formulaVersion` even for a five-input worksheet. Default preview responses stay compatible with this schema while newer fields use family-aware opt-in (`test_published_preview_client_and_family_aware_opt_in`).
3. **Broker spot refreshes preserve `basis.dataVersion`:** Intraday broker spot price updates intentionally do not bump `basis.dataVersion` on valuation previews, so users editing valuation assumptions do not have in-progress saves invalidated by live ticks (`test_valuation_preview_prices_held_securities_at_the_broker_price`).
4. **Decision days follow the broker's UTC trade day:** Unlike earnings calendars (which use the listing's exchange-local timezone), broker trade decisions are keyed by the broker's UTC trade day. `models/as-of?day=YYYY-MM-DD` therefore includes model versions saved through the end of that UTC day (`test_review_finds_the_version_saved_by_the_end_of_a_decision_day`).
5. **SQLite WAL `-shm` exclusion in read-only valuation evidence checks:** `SqliteDatabase` runs in WAL mode (`PRAGMA journal_mode=WAL` in [sqlite.py](../../hub/backend/src/trading_max/infrastructure/sqlite.py)). Even a strictly read-only `SELECT` query (`EstimateHistory.valuation_window` in [estimate_history.py](../../hub/backend/src/trading_max/research/estimate_history.py)) can update volatile read marks in the SQLite shared-memory WAL-index file (`*-shm`). To distinguish SQLite coordination bytes from durable writes without weakening the read-only check, `test_estimate_history_is_read_only_and_revisions_match_currency_period_and_cutoff` (`test_valuation_evidence.py:553`) combines three guards:
   - Byte-for-byte before/after snapshots of all durable files under `tmp_path`—including the main `.sqlite` database, `-wal` file, and snapshot artifacts—excluding only `*-shm` files (`durable_bytes()` at line 588).
   - SQLite trace verification (`connection.set_trace_callback`) asserting exactly one statement executes and starts with `SELECT`.
   - Write-path denial monkeypatches (`Path.write_bytes`, `Path.write_text`, `ArtifactStore.publish_typed`, `EstimateHistory.append`, `EstimateHistory.recover`, `SqliteDatabase.transaction`) that fail immediately if called.

## Consequences

- Refactoring residual-income algebra cannot silently introduce drift beyond `1e-12`.
- In-progress valuation drafts stay saveable across intraday spot ticks without weakening optimistic concurrency on underlying fundamentals or snapshot revisions.
- Callers comparing decision dates against exchange-local earnings dates must convert rather than assuming shared timezone semantics.
- Read-only valuation evidence tests tolerate volatile SQLite WAL-index (`-shm`) coordination marks while still failing on any change to `.sqlite`, `-wal`, or snapshot files, any non-`SELECT` SQL statement, or any call into application write paths.
- References: [test_valuation_evidence.py](../../hub/api/tests/test_valuation_evidence.py), [test_research_model_routes.py](../../hub/api/tests/test_research_model_routes.py), [test_valuation_notices.py](../../hub/api/tests/test_valuation_notices.py), [valuation-preview-v1-schema.json](../../hub/api/tests/fixtures/valuation-preview-v1-schema.json), [sqlite.py](../../hub/backend/src/trading_max/infrastructure/sqlite.py), [estimate_history.py](../../hub/backend/src/trading_max/research/estimate_history.py).
