# Desktop upgrade recovery

Status: implementation of the existing local-workspace upgrade safety gap.

## Scope

Before a newer bundled App opens an existing local workspace database, create a
pre-upgrade copy of the workspace outside it. No service runs at that point, so
every file, SQLite WAL files included, is copied byte for byte as an APFS clone,
with a plain copy where cloning is unavailable. A transaction inventory records
each copied entry with its SHA-256. The copy exists only until the upgrade
commits or rolls back. Public signed
installers arrived in 1.11.0; [in-app updates](desktop-in-app-updates.md) are a
separate 1.12.0 capability.

## Transaction

The supervisor owns the workspace runtime lock throughout capture, startup and
any recovery. A durable journal binds the workspace UUID, absolute path, original
version and target version to one copy. Commit the new manifest version only
after the API and web entry are responsive and existing snapshot readiness is
verified, then delete the copy. A failed or cancelled pre-commit startup stops
owned children and restores the copy. An interrupted transaction resumes recovery on
next open before starting any service. A later runtime failure after commit does
not rewind new financial records.

Restore in two journaled phases while retaining the same runtime lock inode:
move failed-start data into a private recovery folder, then move the copied
entries into the original folder. Keep logs, credentials and the lock
outside the swap. Interrupted moves are idempotent; unknown/conflicting entries
stop recovery rather than overwrite data. Retain the failed state for diagnosis.
Every start or resumption of a rollback first checks the copy against the
inventory, counting entries already moved back while restoring, and the restored
workspace is checked again before the rollback is recorded as complete.
A copy left by a killed capture or commit is removed on the next open, once no
transaction needs it.

Atomic recovery currently requires the workspace and recovery directory to be
on the same filesystem volume. A cross-volume upgrade is rejected before
starting migrations; recovery rechecks this before moving entries. Existing
same-version workspaces are not restricted by this upgrade-only check.

## Boundaries and alternatives

Keychain credentials and the App connection profile are never part of the
transaction. Remote-server sessions cannot invoke it. A copy failure, too little
free space for the databases or the 5-minute time budget stops before services
start. A same-version reopen needs no new
recovery copy. Existing source installations keep their existing deployment
controller. Full directory renaming was rejected because it would replace the
locked inode and allow another process to race startup. Restoring only SQLite
was rejected because snapshot pointers, imports and settings must agree.

A previous binary is not silently launched or downloaded. This protects data
when a user installs a newer App; verified binary replacement belongs to
the separate in-app updater. After a failed upgrade, the existing recovery
screen reports the restored state and supports retry with a fixed/previous App.

Releases before 1.97.16 kept a deduplicated recovery repository instead. A
transaction those releases left unfinished cannot be resumed by a newer App.
It stops with an error and leaves the workspace unchanged.

## Acceptance

Synthetic tests cover successful upgrade/reopen, failed migration/startup,
process interruption in each restore phase, a busy workspace, future schema,
tampered recovery metadata, a missing or corrupt copy, resumed phases, the time
and space limits, WAL contents, byte-identical files and unchanged
connection/credential boundaries. Packaged-runtime tests
exercise the actual bundled migration implementation and verify no installation writes.
Real-account checks only open an existing approved local workspace; no fault
injection or deliberate rollback is performed against production.
