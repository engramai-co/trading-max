# ADR-0018: Trading 212 broker sync, pacing, and reconciliation

## Status

Accepted

## Context

Trading 212 is the primary broker source for Trading Max accounts. Its public API (v0) and asynchronous CSV exports expose several operational and accounting constraints that cannot be safely inferred from payload types alone:

- Strict, heterogeneous per-endpoint rate limits, plus dynamic runtime throttle headers and pre-signed export download URLs hosted off-origin.
- Separate HTTP reads for account summary (`/equity/account/summary`) and open positions (`/equity/positions`), creating brief cross-request valuation skew around US session boundaries.
- Non-obvious balance and cash semantics: `totalValue` includes cash held for pending orders (omitted from `availableToTrade`), while uninvested pie cash (`cash.inPies`) is reported separately and may already be folded into `investments.currentValue`, whereas `/equity/positions` values only filled shares.
- CSV export constraints: intervals are evaluated in UTC, any single export is capped at one year, pre-account windows return an empty HTTP `200` body, overlapping reports differ in omitted security columns and mutable descriptive labels, optional fee/result columns may be blank vs. malformed, and exchange rates follow a fixed quote-per-settlement orientation.
- Concurrent execution across a full-refresh lane (reconciled ledger and snapshots) and a ten-minute intraday valuation lane (`snapshot_only`) sharing snapshot storage and broker rate budgets.

## Decision

Personal tailnet workers select only explicitly configured, enabled Trading 212 accounts. Local workstation credential discovery remains available.

Settings stores the tested environment alongside the key pair in each profile’s keyring record. Full and intraday sync resolve them together, and the credential fingerprint covers the saved environment. Only records missing the field use the process default (`T212_ENVIRONMENT`, otherwise `live`). A malformed record stops credential lookup.

Before contacting the broker, both lanes reject an environment that conflicts with the retained export manifest. This also prevents a failed connection from pulling the other environment’s last snapshot into a partial refresh.

### API pacing, retry safety, and export download isolation

- **Static even-pacing floor and read-only allowlist** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`_REQUEST_INTERVALS`) spaces requests evenly using static minimum intervals derived from the Trading 212 public API v0 OpenAPI specification (`https://docs.trading212.com/_bundle/api.json?download=`). This table doubles as the endpoint allowlist and as the floor that stricter runtime `x-ratelimit-limit` and `x-ratelimit-period` headers can raise:

  | Method | Endpoint | Published quota | Minimum interval |
  |---|---|---|---|
  | `GET` | `/equity/account/summary` | `1 / 5s` | `5.0s` |
  | `GET` | `/equity/positions` | `1 / 1s` | `1.0s` |
  | `GET` | `/equity/orders` | `1 / 5s` | `5.0s` |
  | `GET` | `/equity/history/dividends` | `20 / minute` | `3.0s` |
  | `GET` | `/equity/history/orders` | `20 / minute` | `3.0s` |
  | `GET` | `/equity/history/transactions` | `20 / minute` | `3.0s` |
  | `GET` | `/equity/history/exports` | `1 / minute` | `60.0s` |
  | `POST` | `/equity/history/exports` | `1 / 30s` | `30.0s` |

- **Shared per-account limiter** — Because each sync job opens and closes a fresh `Trading212Client` HTTP session, [`hub/backend/src/trading_max/application/broker_sync.py`](../../hub/backend/src/trading_max/application/broker_sync.py) (`Trading212BrokerSync._new_client`) injects the per-`(environment, profile)` `Trading212RateLimiter` owned by `Trading212BrokerSync` (guarded by `_rate_limits_lock`) into every client instance to retain cooldowns and pacing across concurrent worker lanes, manual retries, and scheduled syncs.
- **Account-wide `429` cooldown** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`Trading212RateLimiter.observe`) treats any HTTP `429` as account-wide via `self._cooldown_until`, preventing a newly triggered sync from immediately replaying earlier endpoints during the broker's throttle window.
- **`Retry-After` floor** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`Trading212Client._request_json`) clamps every computed `429` cooldown to at least `sent_at + interval(endpoint) - now`, so `Retry-After: 0` (or shorter) can never bypass per-endpoint pacing.
- **Seconds and milliseconds reset parsing** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`Trading212Client._reset_delay`) accepts `x-ratelimit-reset` as either documented Unix seconds or millisecond epoch timestamps by dividing parsed values `>= 1_000_000_000_000` by `1000` before subtracting wall-clock seconds.
- **Finite retryable status sets and `429`-only `POST` retries** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py#L634) (`Trading212Client._request_json`, lines [`634`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py#L634) and [`700`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py#L700)) restricts in-client automatic retries on `POST /equity/history/exports` (the only allowlisted `POST` endpoint) strictly to HTTP `429`, where broker rejection is guaranteed; `POST` never replays on `{408, 500, 502, 503, 504}`, other server errors, or `httpx.RequestError` because the broker may already have enqueued the export. For `GET`, `_request_json` retries only the finite status set `{408, 429, 500, 502, 503, 504}` plus `httpx.RequestError`; other `5xx` statuses such as `501` and `505` fail immediately without retry (distinct from `Trading212HTTPError.retryable`, which marks any `status_code >= 500` as retryable error metadata for callers).
- **No Basic Auth on signed export downloads** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`Trading212Client.download_export`) streams pre-signed HTTPS `downloadLink` URLs (`download_link`) with `auth=None` and `follow_redirects=True` so Trading 212 Basic Auth credentials are never sent to third-party object storage hosts outside `live.trading212.com` or `demo.trading212.com`.

A transport failure opening or reading a signed download raises a retryable
`Trading212ExportError` for that profile. Discard the partial file and let
[the other accounts publish](0139-partial-account-publication.md).

### Export windows, yearly backfill, normalization, and deduplication

- **UTC export window end date** — [`hub/backend/src/trading_max/application/broker_stages.py`](../../hub/backend/src/trading_max/application/broker_stages.py) (`BrokerSyncStage._window`) computes the export end date using `(now or datetime.now(UTC)).astimezone(UTC).date()` instead of local `date.today()`, avoiding future-date rejections around local midnight in east-of-UTC timezones (e.g. BST/CEST). Local-day UI boundaries map separately in London time.
- **365-day backward backfill** — Reconciling open positions alone misses fully closed campaigns and old external cash flows. When `request.coverage == 'complete'` and either position reconciliation mismatches or `request.complete_history` is set, [`hub/backend/src/trading_max/application/broker_sync.py`](../../hub/backend/src/trading_max/application/broker_sync.py) (`Trading212BrokerSync.sync`) walks backwards in 365-day inclusive slices (`older_end - timedelta(days=364)`) down to `request.history_floor` (default `2016-01-01`), reusing cached immutable exports and consolidated history on later runs.
- **Silent years** — Empty exports are retained as evidence for their interval only. Continue to the configured floor even after reconciling current positions.
- **Empty pre-account export normalization** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`Trading212Client.download_export`) normalizes a whitespace-empty HTTP `200` export body into a header-only UTF-8 CSV containing `sorted(REQUIRED_EXPORT_COLUMNS)` before passing it to `inspect_export_csv`. Non-empty malformed files still fail strict schema validation.
- **Pending reports** — When a report returns `Failed` or `Canceled`, clear that window’s pending ID and propagate the error. The next sync requests a replacement. Keep the ID across throttling, timeouts and missing download links so the next sync resumes polling.
- **Overlapping exports** — [`reconcile_export_rows`](../../hub/backend/src/trading_max/domain/transaction_identity.py) matches broker IDs first. It skips empty fields and ignores `Name`, `Merchant name` and `Merchant category` on identified rows.
- **Rows without IDs** — Cash rows match on action, UTC time, total, currency and notes. Other populated fields must agree where both rows supply them. Non-cash rows include the full normalized field set in the key. See [ADR-0144](0144-transaction-identity.md) for ambiguity and repeated occurrences.

### Cash history pagination

[Trading 212](https://docs.trading212.com/api/historical-events/transactions)
returns up to 50 transactions per page. A [full read](https://docs.trading212.com/api#pagination)
follows each `nextPagePath` until it is null. The API gives no ordering
guarantee for late entries. Incremental sync keeps new references through
the first page containing a cached reference. This assumes any new movement
absent from the CSV appears by that page. `complete_history` extends
CSV coverage. It also rechecks API history for retained currency conflicts on
cash-only accounts.

In the [synthetic replay](../../hub/backend/tests/unit/test_cash_history_pagination.py),
the CSV and page one hold 50 deposits of £2. Only page two contains an older
£50 transfer. With £150 broker cash, an empty cache reads both pages and
verifies 51 movements. A cache of the 50 deposits reads only page one. Positions
reconcile, but the £50 gap leaves cash flows unverified and suppresses returns.
Moving the transfer to page one restores verification with the same cache.
There is no confirmed broker example of a late insertion beyond the overlap,
so keep incremental reads.

### Balance, pie-cash, position, and FX reconciliation

- **Summary cash and pending orders** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`BrokerAccountSummary`) models `cash_reserved_for_orders` and `cash_in_pies` as separate `Decimal` fields. `cash_total` always sums `cash_available + cash_reserved_for_orders` and includes `cash_in_pies` only when adding it brings `cash + investments_value` strictly closer to `total_value`.
- **Pie cash excluded from investment-vs-positions comparison** — [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`broker_snapshot_reconciliation`) subtracts `cash_in_pies` from `investments_value` before comparing against summed position values whenever `cash_in_pies > 0` and `cash_total == cash_available + cash_reserved_for_orders`, leaving `total_check` calibrated against raw `totalValue`.
- **Pie cash reclassified into `cash_gbp` for NAV** — [`hub/backend/src/trading_max/analytics/accounts.py`](../../hub/backend/src/trading_max/analytics/accounts.py) (`account_snapshot_metrics`) adds `reconciliation.pie_cash_in_investments_gbp` to `cash_gbp` and subtracts it from `investments_value_gbp` in `AccountSnapshotMetrics`, keeping `total_value_gbp` unchanged and exposing `pie_cash_in_investments_gbp` explicitly so unfilled pie orders do not appear as missing cash or spurious deposits.
- **Bounded-export negative ledger residuals** — A bounded rolling export may contain only the closing sale of a position opened before the window. [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`reconcile_positions`) skips differences where `api_quantity == 0` and `ledger_quantity < 0`, while still requiring exact tolerance-bounded matches for every positive ledger residual and every non-zero live position; overall status remains governed by `coverage`.
- **Verified persistence order** — [`hub/backend/src/trading_max/application/broker_sync.py`](../../hub/backend/src/trading_max/application/broker_sync.py) (`Trading212BrokerSync.sync`) enforces `request.strict_reconcile` and raises `Trading212ReconciliationError` before calling `store.write_snapshot` and `store.write_cash_transactions`, so raw state advances only with a verified ledger boundary.
- **Position FX impact decomposition** — When a broker snapshot omits `fx_impact_gbp` on a non-GBP position, [`hub/backend/src/trading_max/analytics/accounts.py`](../../hub/backend/src/trading_max/analytics/accounts.py) (`_position_metrics`) computes `local_effect = current_value_gbp * (1 - average_price_paid / current_price)` at today's FX rate and assigns the residual `(unrealized_profit_loss_gbp - local_effect)`, rounded to `0.01` GBP, as `fx_impact` (revaluation of the historical cost basis).

### Account identity

Full and intraday syncs bind each profile to the Trading 212 environment and non-empty account summary ID before reading cached history or writing observations. Existing exports identify their account via `latest_export.json`. A private `account_identity.json` covers new profiles during interrupted backfills and before the first export. Older snapshot-only histories use the latest private snapshot.

When both profiles are new, compare their first snapshots before binding either. Reuse those same reads for the refresh. A provider failure still allows the other profile to sync.

Key rotation preserves the binding. A changed or unverifiable identity stops the refresh, including partial publication. Duplicate identities among selected profiles also stop aggregation on cached rebuilds. The account ID stays out of account metrics and error messages.

### Snapshot storage, reconciled fallback, and intraday fail-soft paths

- **Same-second snapshot tie-breaking** — Snapshot filenames use 1-second UTC resolution (`%Y%m%dT%H%M%SZ`). [`hub/backend/src/trading_max/ingestion/brokers/trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py) (`ManagedAccountStore.write_snapshot`) writes `snapshot_<ts>_live.json` for intraday fetches versus `snapshot_<ts>.json` for full syncs, preserving both observations and relying on ASCII ordering (`'_' > '.'`) so the live file sorts last on a tie.
- **Bounded reconciled fallback for snapshot-reusing jobs** — To absorb transient session-boundary skew between summary and positions requests, [`hub/backend/src/trading_max/application/account_stages.py`](../../hub/backend/src/trading_max/application/account_stages.py) (`RECONCILED_FALLBACK_WINDOW`, `AccountSnapshotStage.run`) allows `_recent_reconciled` fallback only when `not intraday` and `context.skip_sync` is true, bounded to `RECONCILED_FALLBACK_WINDOW` (`30` minutes) across at most `RECONCILED_FALLBACK_CANDIDATES` (`12`) prior snapshots. Full refreshes must reconcile their own freshly synced snapshot or raise `account.snapshot_invalid`.
- **Fallback audit trail without quality downgrade** — [`hub/backend/src/trading_max/application/account_stages.py`](../../hub/backend/src/trading_max/application/account_stages.py) (`AccountSnapshotStage.run`) records reconciled fallback notices in `fallback_notes` separately from account warnings so `StageResult.warnings` logs them without downgrading per-account or aggregate `ArtifactQuality.status` from `'verified'` to `'warning'`.
- **Intraday position wire shape** — [`hub/backend/src/trading_max/application/account_stages.py`](../../hub/backend/src/trading_max/application/account_stages.py) (`AccountSnapshotStage.run`) publishes intraday position detail only when reconciled against summary investment value excluding unfilled pie cash (via `intraday_account_value`), serializing with `exclude_none=True` so unreconciled payloads omit null position fields and match the legacy summary-only wire shape.
- **Fail-soft supplemental live cash transactions** — On the ten-minute `snapshot_only` lane, [`hub/backend/src/trading_max/application/broker_sync.py`](../../hub/backend/src/trading_max/application/broker_sync.py) (`Trading212BrokerSync._record_live_cash_transactions`) re-raises `WorkerShutdown` but catches all other exceptions, logs a warning, and clears stale live cash-transaction files so optional single-page cash evidence never drops a live valuation.
- **Digest-matched live cash-flow baseline and fail-soft read** — [`hub/backend/src/trading_max/application/live_cash_flows.py`](../../hub/backend/src/trading_max/application/live_cash_flows.py) (`live_cash_flow_refs`) passes both `account/intraday/{profile}.json` and `account/{profile}.json` (when present in the prior snapshot manifest) to `extend_live_cash_flows` so `account_state_digest` matching selects the exact reconciled baseline across alternating full-refresh and intraday publications. On `(OSError, KeyError, TypeError, ValueError)`, it skips emitting a new `account_cash_flows` artifact so the previous verified artifact remains in the manifest without certifying an unreadable ledger or interrupting valuation collection.

### Ledger parsing, marker fidelity, and trade-price evidence

- **Blank vs. malformed optional columns** — [`hub/backend/src/trading_max/analytics/ledger.py`](../../hub/backend/src/trading_max/analytics/ledger.py) (`load_transactions`) checks `absent = raw.isna() | raw.astype(str).str.strip().eq('')` on `'Currency conversion fee'` and `'Result'` before `pd.to_numeric(..., errors='coerce')`, filling only truly absent cells with `0.0` while preserving malformed populated strings as `NaN` so they surface downstream as explicit `GbpIssues` (`'invalid native amount'`) in `normalize_transactions_gbp`.
- **Raw fill ticker beside ISIN-resolved marker ticker** — [`hub/backend/src/trading_max/analytics/ledger.py`](../../hub/backend/src/trading_max/analytics/ledger.py) (`transaction_marker_rows`) groups fills into daily `B`/`S`/`T` markers keyed by canonical ISIN-resolved `'ticker'`, while storing the raw stripped export instrument string as `'broker_ticker'` on each individual fill dict whenever non-empty for downstream listing verification.
- **Exchange-rate orientation** — [`hub/backend/src/trading_max/analytics/trade_prices.py`](../../hub/backend/src/trading_max/analytics/trade_prices.py) (`_quoted_prices`) treats Trading 212 `exchange_rate` as quote units per settlement unit and computes `prices[wallet] = price / rate / wallet_divisor` when `wallet != quote` (with fill price in `price_currency`).
- **Execution-pinned cross-currency FX** — [`hub/backend/src/trading_max/analytics/trade_prices.py`](../../hub/backend/src/trading_max/analytics/trade_prices.py) (`_chart_price`) reads cross-currency rates exclusively from `fill['price_fx']` published by `record_price_fx` for that specific execution (anchored via `GBP = 1.0`), returning `None` if absent rather than falling back to live FX or other fills.
- **Legacy unit-less side averages fail closed** — Historical marker publications written before per-fill pricing omit the `'price'` key altogether, whereas current publications always emit `'price'` (with `None` when an individual fill lacks a price). [`hub/backend/src/trading_max/analytics/trade_prices.py`](../../hub/backend/src/trading_max/analytics/trade_prices.py#L76) (`average_fill_price`) returns `None` for the entire side average if `'price' not in fill` for any matching-side fill, skipping only fills where `fill['price'] is None`.

## Consequences

- Even pacing and account-wide `429` cooldowns prevent burst throttling and zero-delay retry loops at the cost of slower best-case history pagination and delaying unrelated endpoints on the same account during a cooldown. Because `Trading212RateLimiter` is held in memory, separate OS processes still do not share pacing state.
- Static endpoint intervals and quote-per-settlement FX parsing track Trading 212 API v0 behaviour and must be updated if the broker alters quotas or rate direction. In `_reset_delay`, `x-ratelimit-reset` values at or above `1_000_000_000_000` are divided by `1000` and interpreted as epoch milliseconds.
- Disallowing `POST` retries on `{408, 500, 502, 503, 504}`, other server errors, and `httpx.RequestError` avoids duplicate export creation and quota waste, while leaving non-listed `5xx` statuses (`501`, `505`, etc.) unretried on `GET` avoids looping on permanent server incompatibilities; recovery waits for the caller's next sync pass.
- Backfill costs more broker requests on first sync. Throttling marks progress as partial without replacing verified history. Retries reuse completed slices, including empty ones. When a rolling start moves forward, close the gap to the previous window boundary before resuming.
- `local_effect + fx_impact` reconciles to `unrealized_profit_loss_gbp` modulo `1p` (`0.01` GBP) rounding without requiring historical entry FX rates. Pie-cash classification relies on proximity to `total_value`.
- Reconciled fallback keeps skip-sync runs green across brief session-boundary skew while preserving persistent mismatches as hard failures; consumers reading only `ArtifactQuality` do not see the job-level fallback note.
- Omitting `None` intraday position fields preserves one wire shape for summary-only readers, requiring consumers to distinguish absent keys from populated lists.
- Preserving the rule that no side average is computed without unit-price evidence is permanent; the legacy missing-`'price'`-key branch in `average_fill_price` is tracked in the Excuses list and can be reviewed once pre-price published marker artifacts are retired or normalized explicitly by a versioned reader.
- Verified by [`hub/backend/tests/unit/test_trading212_adapter.py`](../../hub/backend/tests/unit/test_trading212_adapter.py), [`hub/backend/tests/unit/test_account_stages.py`](../../hub/backend/tests/unit/test_account_stages.py), [`hub/backend/tests/unit/test_live_cash_flows.py`](../../hub/backend/tests/unit/test_live_cash_flows.py), [`hub/backend/tests/unit/test_ledger.py`](../../hub/backend/tests/unit/test_ledger.py), [`hub/backend/tests/unit/test_gbp_ledger.py`](../../hub/backend/tests/unit/test_gbp_ledger.py).
