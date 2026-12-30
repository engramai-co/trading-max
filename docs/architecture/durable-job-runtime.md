# Durable job runtime

## Control plane and worker boundary

When a refresh is submitted, the API inserts durable records into `jobs`, `job_stages` and `job_events` inside `trading_max.db` (SQLite `WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, upgraded to `FULL` inside `durable_write()` during `prepare_publication` before swapping `latest.json`) and returns immediately with a `JobRecord`. Job logs live on disk at `<data_root>/logs/jobs/<job_id>.log` (read via redacted 200,000-byte tail).

`hub/api/trading_max_api/worker_main.py` instantiates `TypedJobManager`, which registers `TypedWorkerRuntime` stages from `trading_max.application`. `TRADING_MAX_EMBEDDED_WORKER=true` is allowed only in dev/tests and is rejected when `TRADING_MAX_ENV=production`.

## Scopes, lanes and priority

Valid job scopes (`domain/contracts.py`): `all`, `accounts`, `research`, `intraday`, `cfd`, `live`, `performance`.

| Worker lane | Worker ID suffix | Triggers claimed |
|---|---|---|
| Main | `<worker_id>` | `on_demand`, `nightly`, `performance`, `research`, `reconciliation` |
| Live | `<worker_id>-live` | `intraday`, `live` |
| Analysis | `<worker_id>-analysis` | `system` (started whenever `analysis_stage` is wired) |

- **Claim priority:** `(on_demand, nightly, reconciliation) > (intraday, live) > (performance, research) > system`.
- **Leases & backoff:** atomic leases default to `300` s (`TRADING_MAX_WORKER_LEASE_SECONDS`). SQLite busy/locked backoff caps at `5` s. `Trading212BrokerSync` shares a `Trading212RateLimiter` per `(environment, profile)`.
- **Watchlist additions.** During an active main refresh, each accepted ticker gets a `follow_up_requested` event. The original job keeps its ticker list across retries. After success, final failure or interruption, the main worker queues one on-demand research job for the distinct requested tickers when the lane is free. It clears `jobs.follow_up_research` in the same transaction as the new job and its stages. A later poll or restart retries an incomplete handoff.
- **Daily reconciliation:** at `daily_reconciliation_time` (default `22:30`), `NightlyScheduler._tick()` submits scope **`all`** (`skip_sync=False`, `trigger="reconciliation"`). Scope `accounts` (`skip_sync=False`) is submitted manually or by `process_account_check` (`trigger="performance"`).
- **Shutdown:** `TypedJobManager.request_stop()` gives all lanes a shared **2.5-second** deadline on both dedicated worker shutdown and API lifespan shutdown.
- **Readiness (`/ready`):** checks `worker_health()` for the main lane and its `-live` companion (`durable-worker-lanes-v1`, matching `pid` and `host`). It does not gate on `-analysis`.

## Structural-change follow-up (`pending_account_check`)

Live anchor jobs persist verified observation evidence into `pending_account_check` in the job-completion transaction. On structural differences (e.g. quantity/holding changes), `process_account_check` queues an `accounts` refresh (`trigger="performance"`, `skip_sync=False`). Failed enqueue attempts back off via `min(900, 30 * 2**(attempts-1))` (30 s to 15 min). Entries clear once a successful `all` or `accounts` sync starting afterward covers that account.

## Snapshot publication and crash recovery

1. `SnapshotStore.publication_lock` serialises publication with an in-process `RLock` plus OS file lock (`flock`/`msvcrt.locking`) on `.publication.lock`.
2. Hidden `.pending-publication` markers track in-progress commits; superseded snapshots receive a `.published` receipt.
3. On restart, `find_publication` reconciles incomplete commits; stale workers hit the `snapshot.superseded` guard rather than overwriting a newer publication.
4. When `TRADING_MAX_LLM_ANALYSIS_ENABLED=true` (default `false`), `on_snapshot_published` queues additive synthesis on every non-`intraday`/non-`live` publication (`research` submits only `["watchlist_opportunity_map"]`; `performance`, `reconciliation`, `accounts`, `cfd`, `on_demand` and `nightly` submit configured lenses).

## Concurrent file ownership and merges

- All private JSON writes use unique mode-`0600` temp files (`_write_private_json`) and atomic rename.
- Main sync owns `pending_export.json`, `latest_export.json`, `cash_transactions.json` and `raw/trading212/{profile}.json`. Live sync owns `live_cash_transactions.json` and `raw/trading212/live/{profile}.json`. Account normalization uses only the current lane’s broker artifact. When upgrading from a version before 1.68.3, finish any running live jobs first.
- File-based snapshot lookups sort lexicographically by filename (`snapshot_<YYYYMMDDTHHMMSSZ>[_live].json`), where ASCII `_` > `.` gives `_live` tie precedence.
- `skip_sync=True` jobs (`performance` and **scheduled** `research` — on-demand `research` skips `accounts.snapshot`) read the newest snapshot on disk with a 30-minute reconciled fallback inspecting at most 12 preceding snapshots (`RECONCILED_FALLBACK_CANDIDATES = 12`).
- Concurrent publications merge `account/nav/valuation_history.json`, `account/nav/cash_flows_{a,b}.json` and `account/attribution/{day_baseline,window_baselines,day,window}.json`; equal-timestamp summary-only rows preserve verified rows.

## Service wiring

- **Local foreground:** `deploy/local/start.sh` spawns a separate `worker_main` child.
- **Local macOS login services:** `com.engram.trading-max.local.worker` (managed by `deploy/local/install-macos-service.py`; upgraded by `deploy/local/upgrade.sh`).
- **Operator macOS service:** `com.engram.trading-max-worker` (`deploy/macos/README.md`). Deployers run `uv sync --all-packages` so `trading_max` is available to both API and worker LaunchAgents.
