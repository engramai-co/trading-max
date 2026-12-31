# Storage maintenance

Covers the operator-managed [macOS service](../../deploy/macos/README.md). State stays outside Git and outside the checkout; credentials remain in the OS credential store. Scheduled backups were removed in `v1.97.16` (note: local workstation `deploy/local/upgrade.sh` separately writes upgrade backups under `~/Backups/Trading Max`).

## Rebuildable query caches

The API keeps two derived SQLite caches separate from business records:

- `runtime/history-query-cache-v1/index.sqlite3` (latest published snapshot reads)
- `runtime/retained-history-query-cache-v1/index.sqlite3` (pinned older snapshot reads)

Each retains at most 2 datasets within a 64 MiB budget. Misses rebuild from the pinned snapshot. If initial creation is interrupted, the next read retries automatically. The API leaves an existing database with an unknown application ID untouched.

To reset a confirmed history cache, stop the API, copy privately if diagnosing, remove only that cache directory and restart. Never delete `trading_max.db` or `artifacts/`. See [history storage](../architecture/history-storage.md#rebuildable-history-query-index).

## Disclosure cache

Scheduled diagnostics sum the larger of logical and allocated bytes for each recognized file under `research-cache/disclosures`. Above 64,000,000 bytes, each round tries up to 512 hash-named HTML documents, least recently used first, stopping at the budget. Cache hits refresh the modification time. Evicted documents download again on demand. If usage remains high, check `storage:filings` and the API logs.

## Live disk readings

The authenticated `/admin/v1/state` response includes optional `dataVolume`
(capacity and available bytes) and `installationSize` (measurement time and
allocated bytes). Free space reflects every application sharing the volume.

On the standard managed Mac layout, the diagnostics loop starts a read-only
`du -kx -d 1` one minute after startup and about every six hours thereafter.
It counts the Trading Max state, service and log directories, breaking out
`research-cache` and service `backups` from their parents. It skips symlinks
and nested volumes. No request walks directories. A failed or timed-out scan
keeps the last complete result and retries after an hour. The dashboard marks
directory readings over eight hours old. No paths, file contents or names
are sent. This measurement does not run the budget census or delete files.

## Verified recovery points

`/admin/v1/state` reports `recoveryPointAgeSeconds` at `evaluatedAt`. The
backup policy provider must supply the capture time of a verified copy and
its successful completion time. A missing or out-of-order pair keeps the
previous capture aging in memory. After restart the provider must report
the latest verified pair again. Disabled backups and unknown captures
return `null`. The default installation has no scheduled backup provider.
Directory sizes and local upgrade copies do not establish recovery coverage.

## Installation budget census

Default budget: `5,000,000,000` bytes (override with `TRADING_MAX_STORAGE_BUDGET_BYTES`, minimum `100_000_000`). Measures both `fileBytes` and `allocatedBytes`, deduplicates hard links by `(st_dev, st_ino)` and skips directory symlinks. Includes live state, retained releases, `backups`, `legacyBackups` (`--legacy-backups`, default `~/Backups/Trading Max`), `logs` (`--logs-root`, default `~/Library/Logs/Trading Max`) and unclassified service files.

Run the installation census manually with Python:

```bash
uv run python tools/storage_budget.py --service-root "$SERVICE_ROOT" --state-root "$STATE_ROOT"
```

Outputs: `maintenance/storage-budget/latest.json` (plus 90-day `history.json`, 7-day growth estimate) and `runtime/storage-budget.json`. Report thresholds: watch `≥70%`, warning `≥80%`, critical `≥90%`, over-budget `>100%`. `trading-max doctor` fails if the census is older than seven days (the growth window). Only fresh reports are displayed and checked against the budget, failing above `100%`. A missing manual census is reported as unmeasured and does not fail the check. The budget never authorises deleting permanent financial records.

## Damaged latest snapshot pointer

Stop the API, worker and other writers. Keep a private copy of the state root.
Run `trading-max repair-latest --state-root "$STATE_ROOT"`. It restores only
`latest.json` after checking the publication receipt, successful queue job,
manifest digest and referenced artifacts. Missing or inconsistent evidence,
including older installations without a receipt, stops repair. Preserve the
snapshots and investigate the failed check. Never choose a run by timestamp.
The queue check opens SQLite in immutable mode to avoid creating sidecars.
If `trading_max.db-wal` is nonempty, start and cleanly stop the Hub before retrying.

## Read-only object packs

Pre-`1.97.16` sealed packs under `artifacts/object-packs/` stay readable; no packing CLI runs and new records are written as loose files ([format details](../architecture/history-storage.md#read-only-object-packs)).

Stop the API, worker and all other writers before running
`trading-max rebuild-pack-index --state-root "$STATE_ROOT"`. The command refuses
an active Hub or an empty pack directory. It verifies sealed packs before
replacing the SQLite index. A corrupt pack leaves the old index intact.

## Shared installed dependencies

`deploy/macos/release-manager.py` hard-links identical read-only files (`0444`/`0555`, including `<4 KiB` nonempty files) across releases into `toolchains/package-blobs` under `SERVICE/.deployment.lock`: Python `site-packages`, standalone web `node_modules`/`.next/static`/`public`, and `.git/objects/pack/*.{pack,idx}`. Empty files, `.pth` files, bytecode, `__pycache__`/`.cache` and symlinks are excluded; new blobs are copied, SHA-256 verified and atomically linked (falling back to independent files on `EXDEV`/`EPERM`/`ENOTSUP`).

To share an existing retained release manually (not directly executable):

```bash
"$SERVICE_ROOT/app/.venv/bin/python" tools/share_runtime_dependencies.py \
  --release "$RELEASE_DIR" --pool "$SERVICE_ROOT/toolchains/package-blobs"
```

Unreferenced pool blobs are not auto-pruned.

## Synthetic write load

Run [the write probe](../../tools/critical_writes.py) on an isolated machine
using the target Python and SQLite build. It creates and removes its own
temporary state, uses the Hub migrations and calls the storage paths directly.
It needs no server, account or broker connection.

```bash
uv run --frozen python tools/critical_writes.py --peak 1 --history 50000 --seconds 1800
```

`--peak` is the baseline in batches per second. The example assumes one and
offers three. Set it from measured peak traffic when available. Each batch
runs five operations concurrently against a history of synthetic completed
jobs. It changes the profile, enrolls and revokes a session, queues and cancels
a job, publishes a Trading 212 CSV and replaces alert state. These make five
SQLite transactions and two file publications. Timing covers each operation
and each SQLite `BEGIN IMMEDIATE` call, excluding HTTP and provider latency.

The JSON report includes the slowest operation, lock waits, error counts and
the first failing sample. A run fails on any write error, a missed load target,
p99 lock wait of 100 ms or more, missing durable commits or a mismatch after
reopening. The probe pins a reader for the last minute, checks for outstanding
frames, releases it and requires an explicit truncating checkpoint to drain
the WAL within two minutes. This measures assisted recovery on an idle writer.
Keep the report outside Git.

Replay the reported sample on fresh synthetic state with the same history
size. Add `--hold-writer` to reproduce lock timeouts and a nonzero exit.
Replay repeats the inputs. Thread scheduling and device latency can differ.

```bash
uv run --frozen python tools/critical_writes.py --peak 1 --replay 7
uv run --frozen python tools/critical_writes.py --peak 1 --replay 7 --hold-writer
```

On 29 December 2026 the example completed 5,400 batches on macOS with SQLite
3.53.0. All 27,000 operations succeeded and the reopened data reconciled.
The 27,000 lock waits had a p99 of 64.08 ms and a maximum of 389.42 ms.
The slowest operation was the profile update in sample 1617 at 411.37 ms.
Releasing the reader and checkpointing cleared 3,048 pinned frames and
reduced the WAL from 14,242,872 bytes to zero in 3.17 ms. These figures
describe one synthetic workload. Production peak and physical power loss
remain unmeasured.
