# Storage maintenance and recovery copies

This procedure is for the operator-managed [macOS service](../../deploy/macos/README.md).
Keep application state and the recovery repository outside the source checkout
and outside Git. A local recovery copy
protects against an upgrade mistake; copy the whole backup repository off-host
to protect against loss of the machine or disk. Credentials remain in their
original credential store and private bootstrap directory.

## Independent deduplicated backups

### Retiring an offline emergency checkpoint

Ordinary queued checkpoints already remove their staging copy after verified
archival. Older operator-created `trading-max-offline-apfs-checkpoint-v1`
directories need an explicit import; ordinary retention never guesses that a
newer snapshot covers an older emergency copy.

For a reviewed checkpoint inside this service's `backups/emergency-checkpoints`,
run the following while no other backup or deployment is holding the repository
lock. This is online maintenance and does not stop the application:

```bash
"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/manage_backups.py" \
  --repository "$SERVICE_ROOT/backups/repository" import-checkpoint \
  "$SERVICE_ROOT/backups/emergency-checkpoints/CHECKPOINT_NAME" --retire
```

Omit `--retire` to import and validate while keeping the complete original tree.
The importer reuses identical repository bytes, preserves the original recovery
date and file manifest, and restores every file into an independent temporary
tree before removing the source. Allow temporary disk space for that restore.
It checks hashes, SQLite integrity, snapshot identity, pack locators and all
historical references. Unknown formats, unlisted files, changed bytes and
symlinks stop retirement.

The original manifest and a small `retirement.json` receipt remain. An
interruption before retirement leaves the original copy intact; an interruption
during removal leaves `.retiring-state`. Rerun the same command with `--retire`
to verify the published recovery point again and finish only the remaining
owned files. Retention protects the published recovery point while a retirement
is unfinished. Imports have deterministic IDs, so retries do not create new
recovery points. The original date means an imported checkpoint cannot satisfy
the requirement for a fresh backup of the running service.

### Regular repository backups

Deployments and the installed nightly LaunchAgent use
`service-root/backups/repository`. Each immutable manifest identifies independent,
SHA-256-checked file blobs. Unchanged files are shared between backup manifests,
but never linked to live application files. SQLite is captured with its online
backup API. The published pointer is pinned before the file inventory. Missing
references, changed files or failed verification stop publication without
pruning any older backup. A concurrent publisher can require a retry.

The backup validates every file's size and digest, SQLite integrity, snapshot
references and the current snapshot's artifact identities. It stores no secrets,
environment files or logs. Old `trading_max-*.tar.gz` archives remain supported
by [the archive restore tool](../../tools/restore_backup.py).

Run these commands with the installed release's Python; `SERVICE_ROOT` and
`STATE_ROOT` below are operator-selected absolute paths, not new defaults:

```bash
"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/manage_backups.py" \
  --repository "$SERVICE_ROOT/backups/repository" create \
  --state-root "$STATE_ROOT" --label manual --artifact-encoding sealed

"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/manage_backups.py" \
  --repository "$SERVICE_ROOT/backups/repository" verify BACKUP_ID

"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/manage_backups.py" \
  --repository "$SERVICE_ROOT/backups/repository" restore BACKUP_ID /absolute/new-recovery-state
```

Restore only accepts a new destination. It verifies into a private staging
directory before atomically publishing the restored state. It never overwrites
running state or replaces credentials. Validate the recovered snapshot before
an operator selects it as the runtime state root. `backup.sh` still supports
legacy archive mode for an explicit invocation; the installed LaunchAgent sets
`TRADING_MAX_BACKUP_FORMAT=repository`.

Managed backups use [incremental background recovery](../architecture/background-recovery.md).
Deployment captures a short pre-migration checkpoint and queues full archival
after health acceptance. Launchd retries queued work every 15 minutes and creates
a daily point when the last verified recovery is at least 24 hours old. Unchanged
checks do no archival work. A queued checkpoint is not reported as a completed
backup. Inspect the persistent result with:

```bash
"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/manage_backups.py" \
  --repository "$SERVICE_ROOT/backups/repository" status
```

`lastSuccessAt` / `lastBackupId` identify the verified recovery point. `deferred`
means resumable work remains; `failed` includes its error. `maintenanceError`
does not erase a successful backup. A managed background run can also be invoked
with `background --state-root "$STATE_ROOT" --service-root "$SERVICE_ROOT"`;
`--force` requests a new point. It still resumes any existing queued point first.
Once `manage_backups.py background` is running, every exit path emits one JSON
status record with its `runId` to `backup.log` (and keeps any prior success
record in `background-status.json` on initialization read failure). A Python
startup failure before the CLI runs leaves no status record, appears in
`backup.error.log`, and shows as a stale backup on the status page after 24
hours.

## Plan, verify, clean in small batches

The retention tool protects the active release and two successive rollback
targets, unfinished deployment recovery records, and any release with running
processes. Git changes or untracked files prevent release cleanup. It retains
the newest three recovery snapshots plus seven daily, four weekly and six
monthly representatives, as well as backups referenced by protected deployments.
Legacy deployment archives retain at least the newest three plus weekly/monthly
representatives and protected rollback copies.

Cleanup fingerprints verify the content of shared, read-only Node executables;
removing another release alias must not stop an otherwise unchanged batch.
Changes to contents, permissions or source identity still invalidate the plan.

Date buckets are a minimum recovery set. Retention also keeps the newest
additional points needed to preserve every original file digest under
`artifacts/`, `snapshots/`, `imports/`, legacy `trading212/` and `raw/` sources,
and lossless archive-compatibility supplements. Equal paths with different bytes are
conservatively retained. Unique history can therefore keep more points than
the date policy alone; capacity warnings never override this protection.

The nightly job applies backup-manifest, orphan-backup-blob, old unprotected
release and unreferenced shared Node retention after its new backup passes verification. Each night is bounded
to 16,384 candidates, 2 GB and a 60-second removal budget; its plan and removal journals are retained. Current and both
rollback runtimes remain protected. Legacy archives and rehearsals still require
the reviewed operator procedure below.
An explicitly overridden backup destination is not automatically pruned.

Small orphan files use batches of at most 64 entries and 8 MiB (a larger single
file runs alone); runtimes, manifests and other large targets run individually.
Each batch durably records its complete pending list, detached paths and final
removal state, avoiding a growing journal rewrite for every file. Time limits
and deployment requests are checked between completed batches. The 60 seconds
cover removal, not the preceding independent restore and reference scan; a
batch already in progress finishes before yielding. Results report total and
removal time, remaining candidate counts/bytes and the limiting budget. A later
nightly run generates a fresh plan and revalidates eligibility before continuing.

Candidates must be at least 24 hours old. Unknown directories, application
snapshots, artifacts, database, broker inputs, credentials and rehearsal trees
are excluded. Orphan backup blobs are collectible only when no existing backup
manifest references them; retiring a manifest and collecting its blobs require
separate plans. This is not application-artifact garbage collection.

```bash
"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/service_retention.py" \
  --service-root "$SERVICE_ROOT" plan --output /private/path/cleanup-plan.json

"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/service_retention.py" \
  --service-root "$SERVICE_ROOT" apply --plan /private/path/cleanup-plan.json \
  --verified-backup-id BACKUP_ID --max-items 2 --max-bytes 5000000000 --max-seconds 60
```

Review the generated candidate paths and byte counts before applying. Apply
requires a recovery snapshot of the active application's state from the last
24 hours and verifies it again; a backup of an unrelated rehearsal cannot qualify.
The deployment lock and repository lock prevent concurrent changes. Deployment
changes, changed target metadata or a plan older than 24 hours stop cleanup.
Regenerate the plan after each batch and check readiness before continuing.

Each target is atomically detached into a private `maintenance/<id>` batch directory,
then removed. A JSON journal records every original path and result. Recovery
records whose runtimes were removed are marked retired. If interrupted, inspect
the journal and any remaining quarantine data before resuming maintenance;
subsequent cleanup refuses to proceed while a journal remains unfinished.
Never remove an arbitrary directory based only on its size or age.

Recovery retention and physical history conversion are separate operations.
The lossless chunk migration below has its own reader, backup and byte-parity
gates. Routine retention does not shorten market or broker history, interpolate
missing observations, or alter financial calculations.

New releases pin the Node executable in `toolchains/node-blobs/<sha256>` and
retain a hard link at each release's `.node-runtime/node`. The shared executable
is copied independently from the external source, checksum-verified and made
read-only; a source upgrade cannot rewrite retained runtimes. Unsupported hard
links fall back to independent copies. Old pool objects qualify for cleanup only
when no runtime links remain, their checksum still matches, and the 24-hour
grace has elapsed. Application state and recovery data never share these links.

## Import an existing recovery date

`import-archive` accepts a dated `trading_max-YYYYMMDDTHHMMSSZ.tar.gz` and leaves
it intact. It streams files into the same independent blob repository, validates
paths and byte budgets, and verifies the database and snapshot before publishing.
Repeated imports of the same archive reuse its manifest. `createdAt` remains the
original UTC recovery date; `importedAt` records the separate import time.

```bash
"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/manage_backups.py" \
  --repository "$SERVICE_ROOT/backups/repository" import-archive \
  /private/backups/trading_max-20260102T043000Z.tar.gz --max-bytes 68719476736
```

Restore the imported ID into a new directory and compare every restored file
with the archive before retiring that exact source archive. Import does not
remove it or qualify as a fresh backup of the active application state. Budget
restored temporary space and process one archive at a time. The archive digest
and original name remain in the manifest for the deletion journal.

## History representation compatibility

See [immutable history storage](../architecture/history-storage.md). The default
writer remains legacy. An operator can use `TRADING_MAX_HISTORY_STORAGE=shadow`
to verify chunked representations while retaining complete original objects.
Reads and downloads support both forms. Physical backups include dependencies;
managed logical backups reconstruct the original envelopes as described below.
Do not opt into `chunked` writes until the active and both protected rollback
releases have the dual reader and have passed restore validation. Installation
and ordinary reads do not trigger conversion; the explicit migration and
activated nightly packing described below have separate verification gates.

## Lossless representation migration

`tools/compact_storage.py --service-root SERVICE check-readers` exercises the
current runtime and both retained rollback runtimes against synthetic compact
artifacts, snapshot indexes, filing caches and independent backup recovery.
Missing or incompatible rollback readers block mutation. Legacy writing remains
the default until this check succeeds; do not bypass it by changing environment
variables on an incompatible installation.

After a fresh, verified recovery snapshot exists, use the `state` or `backups`
subcommand with `--state-root STATE --verified-backup-id ID`. Both operations
accept `--max-files` and `--max-bytes` to bound each run. They acquire the service
deployment lock and coordinate with the recovery repository lock. Inspect their
JSON reports before increasing an initial migration's budget.

State migration preserves artifact identities, exact original envelope bytes,
all historical records and immutable filing text. A prepared journal precedes
each atomic replacement. Restart reconciles interrupted entries; unexpected
content stops the run. A failed verification restores the original content.
Mutable filing result caches are allowed to expire and rewrite normally, rather
than being raced by the migration. No unique financial observations are pruned.

Recovery compaction shares independently owned blocks while retaining original
manifest IDs, recovery dates and file SHA-256 values. Each original compressed
blob is retired only after the replacement reproduces every original byte. A
failed replacement is removed so it cannot hide the valid original recovery
blob. Re-running a completed batch is safe; repeated observations are shared,
not interpolated or downsampled. Directory entries are synced after publication
so a crash cannot publish a descriptor before its durable block writes.

The optional logical recovery mode uses `--artifact-encoding logical`. Managed
nightly backups now use `sealed` recovery; deployment queues archival from a
physical checkpoint. The following describes the retained logical compatibility path.
They recover each JSON artifact as its exact original envelope, so old full JSON
and new live descriptors share one independent recovery representation. Physical
live chunks are not copied a second time. Binary source artifacts, SQLite and
all non-artifact files keep their existing byte-preserving contract. Original
artifact IDs, amounts, timestamps and provenance remain unchanged. Existing
physical backup manifests remain valid and are never rewritten.

Logical backup capture and each full backup verification use separate, fresh
16 MiB byte caches, each bounded to 512
entries, for unchanged chunks already read and checksum-verified during that
operation. File identity changes invalidate a cache hit. This does not persist
verification results across backups or skip original-file checksum, SQLite,
or snapshot validation.

Full maintenance scans additionally keep individually compressed, already
verified pack records in temporary memory. Each pack reader is capped at
512 MiB including an allowance for record metadata; recovery verification uses
two independent readers, capped at 1 GiB in total, plus its current envelope
buffers. Capture releases its cache before verification starts. Interactive
requests do not enable this scan cache, and no extra persistent copies are
created. Source file identity and locator claims are checked on every cache hit;
new verification operations start cold. This avoids repeatedly decompressing
an entire cold block to read each small record it contains.

`manage_backups.py` writes phase and aggregate progress to stderr while reserving
stdout for its final JSON result. A `backup-published` event means recovery has
passed; subsequent `packing`, `retention` and `storage-census` events describe
separate maintenance work. Deployment logs expose these events as they happen.
The CLI defaults to a 1,800-second cooperative budget, adjustable with the global
`--max-seconds` option. It checks the budget between files and maintenance stages
and fails closed at a safe checkpoint rather than interrupting an atomic write
or skipping verification. Inspect the reported stage before retrying a timeout.

Within one envelope, sealed chunk reads are grouped by physical block, then
reassembled in the original order. Selected bytes are bounded by the envelope
format limits before block decoding; a temporary envelope buffer is released
after reconstruction. This is separate from the 16 MiB reusable cache. Loose
chunk corruption remains an error even if an equivalent sealed record exists.
Only a concurrently retired, missing alias may fall through to its sealed copy.

The library and manual CLI retain `physical` as their default. A logical restore
materializes full JSON envelopes; allow their reported `logicalBytes` on the
recovery disk, then use the verified state compactor if desired. The current and
both protected rollback runtimes must support packed recovery before enabling
this mode. Deleting the live state does not affect the independent backup.


Incremental capture identifies each artifact and its chunk dependencies by their
physical file identity and individual sealed record locators. Adding unrelated
records or rebuilding an equivalent locator index no longer invalidates every
old source entry. Changed dependency bytes or locators still require fresh
capture; the independent backup always receives full verification. Older cached
source identities are harmlessly refreshed on the first capture after upgrade.

## Rebuildable query caches

Portfolio history requests use the derived
`runtime/history-query-cache-v1/index.sqlite3` cache, separate from durable
business records. It retains at most two datasets within a 64 MiB file budget.
A cache miss rebuilds from the pinned snapshot; it cannot change historical
values. The exact versioned directory is excluded from repository and manual
archive backups. Other runtime state remains subject to its existing contract.

For suspected cache corruption, stop the API, preserve a private diagnostic copy
if needed, then remove only this derived directory and restart. Do not delete the
business database or immutable source artifacts. See the
[query-cache recovery contract](../architecture/history-storage.md#rebuildable-history-query-index).

## Daily installation budget

The default complete installation budget is 5,000,000,000 bytes, configurable with
`TRADING_MAX_STORAGE_BUDGET_BYTES`. The daily census includes live state, all
recovery copies, all retained releases, service tools/rehearsals, logs and the
legacy archive directory. It measures both file lengths and allocated blocks,
deduplicates hard links and does not count the app symlink again. Unclassified
files inside the service directory remain included. Global shared developer-tool
caches outside these roots are not attributed to this installation.

The nightly repository workflow also limits the publicly retrievable filing
cache to 64 MB, with a 24-hour grace period and a per-run maximum of 256 files or
128 MiB. Recently accessed filing documents are retained first. Broker exports,
original account observations, quote history and application snapshots are never
cache-eviction candidates. New backups omit only the disposable disclosures
cache; old recovery manifests and archives retain their exact restore contract.

Reports live in `maintenance/storage-budget/latest.json` under the service root
and `runtime/storage-budget.json` under state. `trading-max doctor` shows the last
census and reports an exceeded budget. A bounded 90-day history estimates growth
from seven-day observations. Thresholds are watch at 70%, warning at 80%, critical
at 90%, and over-budget above 100%. A census can be refreshed with
`tools/storage_budget.py --service-root SERVICE --state-root STATE`.

This is a capacity policy, not permission to erase permanent financial records.
If unique records eventually approach the budget, archive or expand storage
before the reserve is exhausted. Maintenance must report any remaining excess
rather than silently downsample observations or stop account ingestion. Fresh
builds and recovery validation require temporary headroom beyond normal steady
state; do not provision a filesystem with only 5 GB of free space.

## Optional immutable object packs

The [object-pack reader](../architecture/immutable-object-packs.md) preserves
logical records while consolidating loose files and repeated recovery catalogs.
This is an operator-managed format rollout. Installing the code leaves it off.
Activation requires the active application and both rollback runtimes to pass
actual pack, manifest-rebuild and independent-restore probes.

```bash
"$SERVICE_ROOT/app/.venv/bin/python" "$SERVICE_ROOT/app/tools/pack_storage.py" \
  --service-root "$SERVICE_ROOT" --state-root "$STATE_ROOT" \
  --verified-backup-id BACKUP_ID check
```

Use `activate` after those checks and a fresh independent recovery point. It
writes a small versioned policy in state and the recovery repository; credentials
are not part of it. Subsequent managed nightly backups publish compact catalog
references and pack at most 65,536 live files / 2 GiB of logical input, plus the
same bounded recovery batch. Each side has a 120-second packing budget, shared
across its cold/hot or chunk/blob stages. Time limits and deployment requests
yield between complete, verified packs; the current pack finishes before yielding.
Reader checks and independent recovery verification precede that budget. Results
include packing time, remaining loose files and the reason for stopping, so a
daily input rate above maintenance throughput is visible. Unchanged sealed bytes are reused. A failed pack
must not prune recovery points; the capacity census still runs.

The same command supports `state`, `backups` and `catalog` for reviewed, bounded
initial-conversion batches. `--max-files` and `--max-bytes` control each batch.
Every invocation verifies fresh recovery and retained readers before changing
representation. Journals are outside business state, under
`maintenance/object-packs`; completed journals are losslessly compressed. An
interrupted batch verifies committed records and remaining originals before
resuming. Changed sources stop conversion without deleting the changed bytes.

Current published outputs and their physical block dependencies use small target
blocks for interactive reads; older source ancestry and independent backup
content use larger blocks. Classification inspects descriptors without decoding
the entire historical provenance graph. All original source records remain
readable and independently recoverable. New records published after classification
wait for the next cycle. Exact endpoints, financial calculations, precision and original records
are unchanged. Backup verification and restore reuse verified logical chunks
within the existing bounded, operation-local cache, including when their loose
files have moved into sealed blocks. Cache hits recheck source identity; each new
verification reads physical content again and every envelope still receives its
full checksum verification. This does not constitute a fixed lifetime storage cap: the
existing complete-installation census and growth alerts remain authoritative.

## Shared installed dependencies

New macOS candidates consolidate identical Python site-package files, Pi and
standalone web dependencies, static web assets and Git pack files into a private
`toolchains/package-blobs` pool. Nonempty files below 4 KiB are included because
their allocated disk blocks also accumulate across retained versions. Empty
files, bytecode, writable caches, server-rendered pages and symlinks are excluded.
Every new pool object is independently copied and checksum-verified before an
atomic hard-link replacement; external package-cache permissions are unchanged.
Pool objects are read-only and separated by executable mode. The current and
rollback releases retain their own links, so removing a different release or an
unused pool name cannot break them. Unsupported hard links keep independent files.

The existing deployment lock serializes this operation. For retained versions,
operators can invoke `tools/share_runtime_dependencies.py --release RELEASE
--pool SERVICE/toolchains/package-blobs` under that same lock, followed by runtime
and rollback validation. This changes installed file representation only; state
and independent backup files are never shared this way.

Nightly retention recognizes immutable aliases by content, and only retires pool
objects with one remaining link after the normal 24-hour grace period. Unknown,
changed or writable objects fail closed. The complete-installation census counts
each physical inode once, including the shared pool and its fallback files.

Manual tar exports of packed state first materialize an independently verified
logical recovery. They do not copy a changing pack locator or rely on loose
aliases remaining present. This preserves original JSON downloads and needs
temporary space for the logical envelopes; repository backups remain the normal
compact nightly path. Temporary export staging is removed after publication.
