# ADR-0135 · Commit before making a replacement visible

Accepted.

Trading 212 originals, imported CFD files, alert state and the snapshot
publication records are commit boundaries. Flush the file before replacing its
name and sync the containing directory afterwards. Sync newly created directory
chains bottom up. On macOS use F_FULLFSYNC at these boundaries and SQLite
fullfsync for durable transactions. Intermediate snapshot objects still use
fsync. The final publication fence covers their prior writes on the same volume.

The old checkpoint queue and its retirement process have been removed. A local
upgrade still creates a private recovery copy. Flush copied files and their
directories before committing the swap intent, then sync the common parent
after each rename. A failed flush is an error even if the new name is visible.

A candidate that starts can record its own restarts and update issue timestamps
in diagnostics.db. Keep those rows across rollback after integrity, schema and
migration checks. Only diagnostics_meta, service_starts and diagnostic_issues
may change here. Business data and pre-start checks retain the original rules.

Tests interrupt publication around receipt, intent, manifest and pointer
replacement and exercise restore interruption. They check process recovery.
Physical power loss, disk firmware and remote filesystems have not been tested.
