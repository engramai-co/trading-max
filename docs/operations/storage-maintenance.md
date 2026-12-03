# Storage maintenance

This page covers the operator-managed [macOS service](../../deploy/macos/README.md).
Application state stays outside the source checkout and outside Git. Trading Max
keeps no backup copies. Credentials remain in their original credential store
and private bootstrap directory.

## Rebuildable query caches

Portfolio history requests use the derived
`runtime/history-query-cache-v1/index.sqlite3` cache, separate from durable
business records. It retains at most two datasets within a 64 MiB file budget.
A cache miss rebuilds from the pinned snapshot and cannot change historical
values.

For suspected cache corruption, stop the API, preserve a private diagnostic copy
if needed, then remove only this derived directory and restart. Do not delete the
business database or immutable source artifacts. See the
[query-cache recovery contract](../architecture/history-storage.md#rebuildable-history-query-index).

## Installation budget

The default complete installation budget is 5,000,000,000 bytes, configurable with
`TRADING_MAX_STORAGE_BUDGET_BYTES`. The census includes live state, all retained
releases, service tools, logs and the legacy archive directory. It measures both
file lengths and allocated blocks, deduplicates hard links and does not count the
app symlink again. Unclassified files inside the service directory remain
included. Global shared developer-tool caches outside these roots are not
attributed to this installation.

Reports live in `maintenance/storage-budget/latest.json` under the service root
and `runtime/storage-budget.json` under state. `trading-max doctor` shows the last
census and reports an exceeded budget. A bounded 90-day history estimates growth
from seven-day observations. Thresholds are watch at 70%, warning at 80%, critical
at 90%, and over-budget above 100%. Refresh a census with
`tools/storage_budget.py --service-root SERVICE --state-root STATE`.

The budget never permits erasing permanent financial records. If unique records
approach it, archive or expand storage before the reserve is exhausted.

## Object packs

Earlier releases consolidated loose files into
[immutable object packs](../architecture/immutable-object-packs.md) as part of the
nightly backup job. Existing packs stay readable. New records are written as
loose files.

## Shared installed dependencies

New macOS candidates consolidate identical Python site-package files, Pi and
standalone web dependencies, static web assets and Git pack files into a private
`toolchains/package-blobs` pool. Nonempty files below 4 KiB are included because
their allocated disk blocks also accumulate across retained versions. Empty
files, bytecode, writable caches, server-rendered pages and symlinks are excluded.
Every new pool object is independently copied and checksum-verified before an
atomic hard-link replacement. External package-cache permissions are unchanged.
Pool objects are read-only and separated by executable mode. The current and
rollback releases retain their own links, so removing a different release or an
unused pool name cannot break them. Unsupported hard links keep independent files.

The existing deployment lock serializes this operation. For retained versions,
operators can invoke `tools/share_runtime_dependencies.py --release RELEASE
--pool SERVICE/toolchains/package-blobs` under that same lock, followed by runtime
and rollback validation. This changes installed file representation only and
never shares application state.
