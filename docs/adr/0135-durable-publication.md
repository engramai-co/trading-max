# ADR-0135 · Commit before making a replacement visible

Accepted.

Trading 212 originals, imported CFD files, alert state and the snapshot
publication records are commit boundaries. Flush the file before replacing its
name and sync the containing directory afterwards. Sync newly created directory
chains bottom up. On macOS use F_FULLFSYNC at these boundaries and SQLite
fullfsync for durable transactions. Intermediate snapshot objects still use
fsync. The final publication fence covers their prior writes on the same volume.

Acknowledge settings changes, device enrollment and revocation, queue requests
(including follow-ups and cancellations), and terminal job results only after
a short `BEGIN IMMEDIATE` transaction commits with `synchronous=FULL` and
`fullfsync=ON`. Scope the flush to those transactions so reads, heartbeats
and renewable leases keep their existing cost. Device sessions retain their
250 ms busy timeout. Exercise these boundaries with the
[synthetic write probe](../operations/storage-maintenance.md#synthetic-write-load).

The old checkpoint queue and its retirement process have been removed. A local
upgrade still creates a private recovery copy. Flush copied files and their
directories before committing the swap intent, then sync the common parent
after each rename. A failed flush is an error even if the new name is visible.

The worker reports a failed snapshot commit if the pointer flush, receipt
rename or directory sync fails. Readers may already see that snapshot.
Both upgrade backup creation and restore check the latest pointer against the
manifest run ID, digest and referenced artifacts. A published manifest requires
a pointer. A first installation with no published snapshot can omit it.

A candidate that starts can record its own restarts and update issue timestamps
in diagnostics.db. Keep those rows across rollback after integrity, schema and
migration checks. Only diagnostics_meta, service_starts and diagnostic_issues
may change here. Business data and pre-start checks retain the original rules.

Before a local upgrade backup, the publication lock protects a retry of the
pending receipt rename. Require the canonical pointer in both files, verified
artifacts and a matching source and scope. Accept one successful job for the
run or a matching job and publication stage that both report
`snapshot.commit_failed`. Sync the visible pointer before the rename and
both directories afterwards. Never change the job outcome or use the pending
marker to reconstruct a missing pointer.

Tests interrupt publication around receipt, intent, manifest and pointer
replacement and exercise restore interruption. They check process recovery.
Physical power loss, disk firmware and remote filesystems have not been tested.
