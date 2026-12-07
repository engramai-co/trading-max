# ADR-0003: Desktop Workspace Isolation and Pre-Upgrade Rollback Lifecycle

## Status

Deprecated — The Tauri desktop App is frozen and scheduled for removal; its installers were withdrawn on 5 December 2026, and these backend modules remain active only until that removal lands.

## Context

Desktop-managed local workspaces must isolate all writable state inside the user-selected folder, reject pre-existing or symlink-redirected directories, and protect SQLite databases against failed schema upgrades across crashes and restarts. Releases prior to `1.97.16` recorded upgrade journals against a recovery repository rather than a per-transaction copy directory, and upgrades run across filesystems with different cloning capabilities (macOS APFS `clonefile` shares blocks; other filesystems copy every byte). Because rollback renames entries atomically via `Path.rename()`, cross-volume layouts fail with `EXDEV`, and `shutil.copytree` collects `OSError` instances into `shutil.Error` instead of stopping immediately when a copy deadline expires.

## Decision

### Workspace containment and inspection ([`backend/src/trading_max/desktop_workspace.py`](../../backend/src/trading_max/desktop_workspace.py))

- **Atomic exclusive creation and scoped cleanup** (`create_workspace`): Call `root.mkdir(mode=0o700)` without `exist_ok` so workspace creation fails atomically on any pre-existing directory, even an empty one. If writing `MANIFEST` fails, unlink only `MANIFEST` and call `root.rmdir()`, because only that attempt owns the newly created folder.
- **No symlinks and read-only compatibility checks** (`inspect_workspace`): Reject any symbolic link anywhere under `root` (`os.walk` with `followlinks=False`) so transplanted state, log, or database symlinks cannot redirect writes into another installation. Inspect `schema_migrations` through a raw `sqlite3` URI with `mode=ro` so compatibility checks run without opening `SqliteDatabase` (no WAL activation, migrations, or table writes).

### Upgrade journal, preparation, and rollback ([`backend/src/trading_max/desktop_upgrade.py`](../../backend/src/trading_max/desktop_upgrade.py))

- **Pre-`1.97.16` journal format boundary** (`_FORMAT`): Tag new upgrade journals with `_FORMAT = 'pre-upgrade-copy'`. Refuse to recover active transactions carrying an unrecognized format so releases before `1.97.16` complete rollback from their recovery repository format.
- **No directory recreation during interrupted recovery** (`recover_interrupted`): Pass `create_parent=False` to `exclusive_lock` when acquiring `runtime.lock` so a workspace folder removed or moved after the initial `root.is_dir()` check is never recreated as an empty directory.
- **Relocatable completed workspaces** (`WorkspaceUpgrade.read`): When a journal matches `workspaceId`, is in a terminal phase (`'committed'` or `'rolled-back'`), and records a different absolute `root` path, return `None` instead of raising a mismatch error. Active non-terminal transactions with mismatched roots still fail closed.
- **Same-volume preflight check** (`WorkspaceUpgrade.check_recovery_volume`): Verify `root.stat().st_dev == home.stat().st_dev` before upgrade preparation or rollback, refusing cross-volume layouts prior to running migrations instead of discovering `EXDEV` mid-rollback.
- **Pre-upgrade capture invariants** (`WorkspaceUpgrade.prepare`): Execute with no service running after rolling back any non-terminal prior transaction:
  - Sweep leftover copy and inventory files from UUID transaction directories left by killed captures or commits once no open transaction exists.
  - Skip capture when `trading_max.db` does not exist yet (newly initialized folders have nothing to migrate and preserve their identity on failure).
  - Require free disk space equal to the full uncloned workspace size plus `64 MiB` so filesystems without block-sharing clones do not run out of space.
  - Record `snapshotRunId` from `SnapshotStore.latest(verify_artifacts=False)` so the desktop supervisor commits a workspace with a prior published snapshot only after the new version reports ready with a healthy worker.
  - Raise `WorkspaceError` (a `ValueError` subclass, not `OSError`) when the 5-minute copy deadline expires so `shutil.copytree` aborts immediately instead of collecting errors and continuing.
- **Crash-resumable rollback and diagnostic retention** (`WorkspaceUpgrade.rollback`): Across the `prepared` → `evacuating` → `restoring` → `rolled-back` state machine, verify full SHA-256 inventory integrity before moving entries on every resumed phase. During `'restoring'`, require already-restored `root` entries and remaining copy entries to be disjoint and their union to equal the captured inventory. After committing phase `'rolled-back'`, delete the pre-upgrade copy and inventory while keeping the failed-start directory for post-mortem diagnosis.

## Consequences

- Pre-existing user directories are never adopted, overwritten, or deleted on collision or failed creation, and transplanted symlinks cannot escape the selected workspace root.
- Interrupted pre-`1.97.16` upgrades cannot be misinterpreted by newer code, requiring users to complete rollback with that earlier release.
- Cross-volume upgrades, insufficient uncloned disk headroom, slow copies past the 5-minute deadline, and corrupted/divergent rollback inventories all fail closed before mutating state or discarding recovery data; failed-start files remain on disk for diagnosis until cleaned up.
- Completed workspaces can be moved freely between paths, and killed-capture leftovers do not accumulate across upgrades.
- Unlike [`backend/src/trading_max/cli.py`](../../backend/src/trading_max/cli.py) (`_migration_versions`), `inspect_workspace` opens `mode=ro` without `immutable=1`, which may still create `-shm` sidecar files on an existing WAL database.
- Both modules and this lifecycle contract should be deleted together when the frozen Tauri desktop App is removed.
- Verified by [`backend/tests/test_desktop_workspace.py`](../../backend/tests/test_desktop_workspace.py), [`backend/tests/test_desktop_upgrade.py`](../../backend/tests/test_desktop_upgrade.py).
