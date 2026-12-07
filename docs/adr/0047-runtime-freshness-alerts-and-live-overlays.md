# ADR-0047: Runtime Freshness, Live Alerts, Overlay Verification, and Worker Readiness

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Hub freshness evaluation, live price alerts, dashboard live overlays, and worker readiness all aggregate asynchronous data produced by overlapping or mixed-version workers. Treating completion timestamps as precedence, trusting producer status flags, or conflating empty workspaces with unknown legacy selections causes stale regressions and false alerts.

## Decision

1. **Distinguish `broker_profiles=()` from `broker_profiles=None`:** In `evaluate_runtime_freshness`, an explicit empty tuple `()` represents an empty workspace or all broker accounts disabled (zero expected accounts, status `not_due`). Unknown selection (`None`) with no snapshot retains the legacy `("invest", "isa")` default for pre-selection callers (`test_explicit_empty_broker_profiles_and_disabled_accounts_are_preserved`).
2. **Order live alert cycles by start time:** Overlapping `AlertMonitor` cycles writing to `LiveAlertStore` resolve precedence by `cycleStartedAt`, not completion wall-clock time, so a slow earlier cycle finishing after a newer cycle cannot overwrite newer state, quotes, or phase (`test_concurrent_background_and_manual_alert_refresh_preserve_newest_quote_and_time`).
3. **Attribute refresh failures by job start time:** Refresh jobs resolve their active broker profiles when execution starts. Attribute failed jobs to accounts by `started_at` (not `finished_at`) relative to account enrollment time, so newly enrolled accounts never inherit failures from in-flight jobs that started before enrollment (`test_same_slot_failure_before_account_enrollment_is_not_attributed_to_new_account`).
4. **Live alerts require a verified current-session quote:** Without a verified current-session live quote, `/v1/research/{ticker}/alerts` must not fall back to the historical snapshot price to emit a `:support-breach` trigger; snapshot-derived triggers remain solely on `snapshot_alerts` (`test_live_alerts_compare_verified_quote_units`).
5. **Re-verify live position overlays:** Dashboard live overlay logic re-checks reconciliation rather than blindly trusting producer flags (`positions_status="verified"` / `checks.positions_match_investments=True`), ensuring a malformed empty live positions list with nonzero `investments_value_gbp` never erases the last verified canonical holding (`test_dashboard_overlays_live_totals_and_only_reconciled_positions`).
6. **Readiness allows mixed-version rolling restarts:** `/ready` checks snapshot availability, bootstrap state, and worker heartbeat freshness only—never cross-component API/worker version equality (`test_mixed_version_and_stale_worker_keep_readiness_semantics_and_preserve_identity`).
7. **Omit worker SQLite metadata when heartbeat is stale (AUD-3.3):** Once a worker heartbeat becomes stale, keep diagnostic identity fields (`version`, `git_commit`, `lease_seconds`) populated but omit worker `sqlite` runtime metadata (`None`) so stale compliance metadata is never reported as live (`test_mixed_version_and_stale_worker_keep_readiness_semantics_and_preserve_identity`).
8. **Safe heartbeat ordering with unparseable rows:** Because `'unknown'` sorts after ISO-8601 digits in SQLite text order, diagnostics `workers_health()` parses and sorts valid timestamps ahead of unparseable rows, while 1.97.10-compatible `worker_health()` preserves SQL `LIMIT 1` selection and degrades without raising when that row contains `'unknown'` (`test_worker_registration_skips_corrupt_or_naive_existing_heartbeat_and_keeps_db_errors`).

## Consequences

- Concurrent cycles, newly enrolled accounts, rolling upgrades, and malformed producer payloads degrade predictably without erasing verified balances or surfacing stale alerts.
- Retaining the `broker_profiles=None` legacy fallback can be reviewed if all callers pass explicit profile sets.
- References: [test_data_freshness_api.py](../../services/api/tests/test_data_freshness_api.py), [test_listing_entrypoints.py](../../services/api/tests/test_listing_entrypoints.py), [test_dashboard.py](../../services/api/tests/test_dashboard.py), [test_version_runtime_reporting.py](../../services/api/tests/test_version_runtime_reporting.py).
