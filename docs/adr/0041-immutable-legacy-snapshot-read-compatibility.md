# ADR-0041: Immutable Legacy Snapshot Read Compatibility and Cache Forensics

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Published snapshots in Trading Max are immutable. Over several releases, artifact schemas gained stricter venue verification, explicit look-through source rows, per-account opening observations, and per-fill trade-marker prices. Existing installations retain older immutable snapshots on disk, and the API also maintains a derived SQLite history cache layered over those originals.

## Decision

API readers upgrade, re-verify, or safely omit fields from older immutable snapshots on read without requiring republication:

1. **Valuation share units and worksheets:**
   - Pre-`shareUnit` snapshots may already carry `reference/security_master.json`; ordinary equity snapshots upgrade cleanly on read (`test_retained_ordinary_snapshot_upgrades_without_republishing`).
   - Retained worksheets lacking newer batch summary fields (`source`, `method`, `model_status`, `ev5`) remain priceable from their five scenario inputs (`revenueCagr`, `targetFcfMargin`, `exitFcfMultiple`, `shareCagr`, `discountRate`).
   - Legacy batch outputs could persist `shareUnit="ordinary"` and `listing` without `shareUnitVenue`; readers re-verify share unit against the quoted listing rather than trusting persisted `shareUnit` alone (`test_catalog_share_type_requires_the_quoted_listing`).
   - Earlier batches recorded Nasdaq's operating MIC (`XNAS`) for every Nasdaq listing tier (`XNGS`, `XNCM`, etc.), so a retained `shareUnitVenue="XNAS"` does not identify the exact tier and must be re-checked against catalog or filing evidence (`test_nasdaq_operating_mic_and_listing_tier_share_one_unit`).
2. **Legacy look-through fund naming:** Older `lookthrough_metrics.json` snapshots whose issuer weights summed to ~98% left funds as direct exposure without a `sources` row. Until look-through runs again, keep those funds unnamed rather than guessing fund identity from ticker alone (which risks ticker collisions) (`test_holdings_name_every_fund_the_look_through_met`).
3. **Legacy attribution opening-day filtering:** `account/attribution/day.json` artifacts written before openings were tracked per account can place a prior trading day's `since` observation under a later `day` (or start a 5D chain before `start_day`). Readers filter out cross-day entries per account rather than rejecting the whole artifact or displaying mixed-day moves (`test_overview_lens_leaves_out_attributions_opened_on_another_trading_day`, `test_attributions_keep_only_accounts_measured_within_their_own_trading_days`).
   During concurrent publication, merged day and window rows reference their account observations directly. The publisher uses these dependencies for recalculation. Same-key attribution links preserve lineage only.
4. **Legacy `trade_markers` artifacts:**
   - The original publisher uppercased raw broker export codes (for example `SYNl_EQ` to `SYNL_EQ`) when a holding had no known alias; readers match case-folded broker export codes (`test_legacy_export_code_matches_one_published_listing`).
   - Historical `trade-markers-v3` publications could aggregate fills from multiple exchange listings into one daily marker row and omit per-fill `price` and `price_currency`, supplying only row-level unitless side averages (`buy_average_price`, `sell_average_price`). Readers partition fills by listing and account and omit row-level averages (`None`) when a daily marker mixes listings (`test_mixed_publication_never_reuses_another_listings_price_or_account`).
5. **Derived history-cache corruption retention:** When a row in the derived SQLite history cache fails integrity verification, fall back to the immutable snapshot originals and intentionally retain the corrupt cache file on disk as forensic evidence rather than deleting it (`test_corrupt_row_never_becomes_a_changed_balance`).
6. **Legacy risk ratios.** Published immutable snapshots can still contain `sharpe_sonia` and `sortino_sonia` in `account/synthetic_nav_metrics.json` and `account/account_reviews.json`. Keep the read-only mappings in `dashboard.py` and `dashboard_models.py` so these values remain available as `sharpe` and `sortino` without rewriting snapshots. New snapshots and API responses use only the new keys (`test_existing_snapshot_risk_ratios_keep_their_values`).

## Consequences

- Historical snapshots remain readable without destructive migration or silent misattribution of prices, share units, fund names, or day changes.
- Reader code carries explicit backward-compatibility branches until older immutable snapshots are retired by retention policy or an explicit breaking snapshot version.
- Corrupt cache files remain inspectable after incident fallback; operators remove or rebuild them explicitly via maintenance workflows.
- References: [test_valuation_evidence.py](../../hub/api/tests/test_valuation_evidence.py), [test_dashboard.py](../../hub/api/tests/test_dashboard.py), [test_api.py](../../hub/api/tests/test_api.py), [test_day_change.py](../../hub/api/tests/test_day_change.py), [test_assistant_insights.py](../../hub/api/tests/test_assistant_insights.py), [test_history_reader.py](../../hub/api/tests/test_history_reader.py).
