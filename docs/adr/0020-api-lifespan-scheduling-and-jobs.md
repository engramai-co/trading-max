# ADR-0020: API caches, scheduler lifespan, job admission, and taxonomy isolation

## Status

Accepted (draft)

## Context

The Hub API process runs alongside a dedicated SQLite-backed worker queue handling live observations, performance/cash-flow reconciliations, scheduled research refreshes, on-demand/automatic LLM analysis lenses, and watchlist taxonomy classification. Poor cache sizing, blocking startup assumptions, backlog replay storms, or conflating internal synthesis jobs with user-facing refreshes degrade responsiveness and corrupt operational status.

## Decision

- **Dashboard cache sizing & best-effort prewarm:** Summary (`include_history=False`) and full (`include_history=True`) dashboard projections are separate immutable views of a run. `dashboard_cache` holds capacity `4` (both views for the active run plus the previous run while a new run warms) so navigating between pages never rebuilds a projection evicted by the other view. `prewarm_dashboard` swallows exceptions from partial runs at debug level and retries on the next poll without advancing `warmed`, while live HTTP requests build on demand and report their own errors.
  - [app.py](../../hub/api/trading_max_api/app.py) (`create_app.dashboard_cache`, `create_app.prewarm_dashboard`)
- **Always-on scheduler lifespan & opt-in dataclass defaults:** Fresh installations can boot before the worker publishes a first snapshot. The API lifespan always starts schedulers and monitors (disabled schedules do no work) so enabling them in Settings takes effect without an API restart. On the `Settings` dataclass, `sector_monitor_enabled` (`False`) and `dashboard_prewarm_seconds` (`0.0`) default off so embedded and test apps opt in explicitly, while `Settings.from_env()` enables them for running services.
  - [app.py](../../hub/api/trading_max_api/app.py) (`create_app.lifespan`)
  - [config.py](../../hub/api/trading_max_api/config.py) (`Settings`)
- **Non-backfilling schedules & slot attribution boundaries:**
  - `IntradayScheduler._tick` delegates priority/conflict rules to job admission (so a scheduled performance job cannot suppress a live observation for the same slot) and retries only the *current* slot on `JobConflict`, never a backlog of older missed observations.
  - `NightlyScheduler._latest_due_slot` catches up at most yesterday's final daily reconciliation after a restart prior to today's first research slot; older missed slots are never replayed.
  - `_scheduler_attempt_outcome` never attributes a job that already finished before an account or ticker was enrolled, even when both fall inside the same scheduler slot.
  - [intraday_scheduler.py](../../hub/api/trading_max_api/intraday_scheduler.py) (`IntradayScheduler._tick`)
  - [scheduler.py](../../hub/api/trading_max_api/scheduler.py) (`NightlyScheduler._latest_due_slot`)
  - [freshness.py](../../hub/api/trading_max_api/freshness.py) (`_scheduler_attempt_outcome`)
- **First-sync account enrollment evidence boundary:** On the local-workspace enrollment surface (gated solely by `deployment_mode == "local_workstation"`, returning `404` in `personal_tailnet` mode), `readiness` alone reports `"ready"` whenever *any* snapshot exists with no bootstrap error and a healthy worker. A previously published old snapshot, a research-only success, a cached rebuild (`skip_sync=True`), or a failed, partial, or in-flight refresh cannot support account enrollment confirmation. `local_workspace` therefore sets `can_confirm` only when at least one Trading 212 account is connected with an available secret, `readiness.status == "ready"`, no job is active (`active_job_id` is unset), the latest full refresh succeeded with `skip_sync=False` and `scope in {"all", "accounts"}`, `full.snapshot_run_id == state.latest_run_id`, and `full.started_at >= updated_at` (the latest updated timestamp across connected accounts).
  - Synced fingerprints must match the connected profiles. The same job must publish that exact selection without sync errors and a `current` entry in `account/nav/status.json` for every profile. The account record must reference its verified broker snapshot. Its observation time must match the NAV status, and the balance presented for confirmation must come from that observation. Retained balances remain readable. A partial or incomplete snapshot cannot establish a new confirmation.
  - Even when `can_confirm` is true, `confirmed` stays `False` until the user checks broker totals and explicitly invokes `POST /v1/local-workspace/confirm` (matching `latest_run_id` and writing the `workspace-confirmation.json` receipt bound to canonical `state_root`, `credential_service`, account credential/secret fingerprint and revision, and `run_id` without storing raw secrets).
  - [routes/local_workspace.py](../../hub/api/trading_max_api/routes/local_workspace.py) (`local_workspace`, `confirm_workspace`)
  - [routes/system.py](../../hub/api/trading_max_api/routes/system.py) (`readiness`)
  - [test_local_workspace.py](../../hub/api/tests/test_local_workspace.py) (`test_valid_sync_requires_explicit_confirmation_and_keeps_no_secrets`, `test_incomplete_or_old_data_never_passes_acceptance`)
- **Typed job queue invariants:**
  - `performance_refresh_needed` checks the verified `account_state_digest` because a research run can refresh the canonical account summary without reconciling its cash-flow ledger; pending ledger reconciliation must stay pending even after summaries match.
  - `stage_plan` lets scheduled research refresh position-dependent look-through by reusing the latest lightweight broker snapshot rather than triggering a full `broker.sync`.
  - `reconcile_watchlist_after_job` preserves previously published research on failed refreshes; only new tickers absent from that snapshot reconcile to `failed`.
  - `process_account_check` treats `QueueConflict` as benign (a newer verified result or user-queued reconciliation won the race).
  - LLM synthesis shares the SQLite queue under a private `trigger="system"` value so it neither blocks nor masquerades as the latest full refresh in public job listings or scheduler status.
  - [ADR-0146](0146-decouple-operational-status-from-product-ui.md) retired the Overview warnings. The Hub still exposes `TypedJobManager.refresh_attention` for repeated failures. A scope's streak is surfaced only after at least three consecutive failures, or at least two consecutive failures lasting at least 30 minutes (`checked_at - failing_since >= timedelta(minutes=30)`).
  - [typed_jobs.py](../../hub/api/trading_max_api/typed_jobs.py) (`performance_refresh_needed`, `stage_plan`, `reconcile_watchlist_after_job`, `process_account_check`, `TypedJobManager.list`, `TypedJobManager.refresh_attention`)
  - [test_refresh_attention.py](../../hub/api/tests/test_refresh_attention.py) (`test_only_repeated_failures_cross_the_attention_threshold`)
- **On-demand analysis lenses & taxonomy audit isolation:**
  - `ON_DEMAND_LENSES` run whenever a real model route is configured, independently of the automatic analysis switch. `TypedAnalysisManager.latest` keeps a generated review readable across newer snapshots via its `recent_id` fallback (the artifact records the snapshot and timestamp it was produced for).
  - Taxonomy classification is an independent audited side effect: `TypedAnalysisManager.submit` permits `watchlist_opportunity_map` queue admission even without a configured provider so an auditable no-provider decision is recorded (other lenses keep strict route admission). `execute` runs taxonomy *before* ordinary synthesis so a schema or provider failure in the legacy opportunity-map lens can never leave a watchlist item stuck in `classifying`. Per-item errors convert to persisted `needs-review` audit artifacts rather than losing pending state (`TaxonomyWorkflowManager.execute`). Taxonomy decision artifact IDs are excluded from `AnalysisRunRecord.artifact_ids`, which is reserved for `AnalysisArtifact` payloads returned by `get_artifact`.
  - [typed_analysis.py](../../hub/api/trading_max_api/typed_analysis.py) (`ON_DEMAND_LENSES`, `TypedAnalysisManager`)
  - [taxonomy_workflow.py](../../hub/api/trading_max_api/taxonomy_workflow.py) (`TaxonomyWorkflowManager.execute`)

## Consequences

- Settings toggles take effect live without restarts, and restarting after downtime triggers bounded single-slot catch-up instead of thundering-herd backfill replays.
- Ledger reconciliation cannot be masked by lightweight summary refreshes, and taxonomy state machines cannot stall on synthesis failures.
- Tests constructing `Settings(...)` directly do not accidentally spin up background prewarm or sector-monitor polling unless they opt in.
- Reconnecting or rotating an account key invalidates prior first-sync eligibility (`can_confirm`) and confirmation receipts until a fresh account refresh runs and the user explicitly confirms the updated broker totals.
