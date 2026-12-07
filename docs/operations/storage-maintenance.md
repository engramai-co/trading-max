# Storage maintenance

Covers the operator-managed [macOS service](../../deploy/macos/README.md). State stays outside Git and outside the checkout; credentials remain in the OS credential store. Scheduled backups were removed in `v1.97.16` (note: local workstation `deploy/local/upgrade.sh` separately writes upgrade backups under `~/Backups/Trading Max`).

## Rebuildable query caches

The API keeps two derived SQLite caches separate from business records:

- `runtime/history-query-cache-v1/index.sqlite3` (latest published snapshot reads)
- `runtime/retained-history-query-cache-v1/index.sqlite3` (pinned older snapshot reads)

Each retains at most 2 datasets within a 64 MiB budget; misses rebuild from the pinned snapshot. To reset a suspected corrupt cache, stop the API, copy privately if diagnosing, remove only that cache directory and restart. Never delete `trading_max.db` or `artifacts/`. See [history storage](../architecture/history-storage.md#rebuildable-history-query-index).

## Installation budget census

Default budget: `5,000,000,000` bytes (override with `TRADING_MAX_STORAGE_BUDGET_BYTES`, minimum `100_000_000`). Measures both `fileBytes` and `allocatedBytes`, deduplicates hard links by `(st_dev, st_ino)` and skips directory symlinks. Includes live state, retained releases, `backups`, `legacyBackups` (`--legacy-backups`, default `~/Backups/Trading Max`), `logs` (`--logs-root`, default `~/Library/Logs/Trading Max`) and unclassified service files.

Since `v1.97.16` removed the nightly backup job, no scheduled runner calls `nightly_storage()` or `bound_filing_cache()`. Run the census manually with Python (`tools/storage_budget.py` is not directly executable):

```bash
uv run python tools/storage_budget.py --service-root "$SERVICE_ROOT" --state-root "$STATE_ROOT"
```

Outputs: `maintenance/storage-budget/latest.json` (plus 90-day `history.json`, 7-day growth estimate) and `runtime/storage-budget.json`. Report thresholds: watch `≥70%`, warning `≥80%`, critical `≥90%`, over-budget `>100%`. `trading-max doctor` displays the last report and fails at `≥100%`. The budget never authorises deleting permanent financial records.

## Read-only object packs

Pre-`1.97.16` sealed packs under `artifacts/object-packs/` stay readable; no packing CLI runs and new records are written as loose files ([format details](../architecture/history-storage.md#read-only-object-packs)).

## Shared installed dependencies

`deploy/macos/release-manager.py` hard-links identical read-only files (`0444`/`0555`, including `<4 KiB` nonempty files) across releases into `toolchains/package-blobs` under `SERVICE/.deployment.lock`: Python `site-packages`, `_pi/node_modules`, standalone web `node_modules`/`.next/static`/`public`, and `.git/objects/pack/*.{pack,idx}`. Empty files, `.pth` files, bytecode, `__pycache__`/`.cache` and symlinks are excluded; new blobs are copied, SHA-256 verified and atomically linked (falling back to independent files on `EXDEV`/`EPERM`/`ENOTSUP`).

To share an existing retained release manually (not directly executable):

```bash
"$SERVICE_ROOT/app/.venv/bin/python" tools/share_runtime_dependencies.py \
  --release "$RELEASE_DIR" --pool "$SERVICE_ROOT/toolchains/package-blobs"
```

Note: `orphan_dependencies()` has no scheduled caller after `v1.97.16`; unreferenced pool blobs are not auto-pruned.
