# 0138. Migration checksums and the rollback window

Accepted. The two SQLite databases already record migration filenames.
Pin their exact bytes in the package and forbid rewriting the published
SQL in CI. A pre-existing ledger attests only to filenames. Checksums
cannot establish the historical contents of a script run before this rule.

On the managed server the stopped-service deploy step verifies the product plan
and migrates the product database. API and worker only verify that ledger.
The diagnostics store independently verifies and migrates on open with FULL
synchronization so it can recover without blocking product startup.
Local source installs retain automatic setup. Changes commit with the
version row, one migration per transaction. Both the recovery check and
execution use SQLite statement boundaries so embedded semicolons stay
inside their statement. New triggers still require a recovery plan.

Append numbered SQL and its SHA-256 to the corresponding lock. Start with
new tables, indexes or nullable columns. Use a separate idempotent backfill
that selects a bounded batch of missing rows and commits each batch.
Reconcile counts and values before switching readers. Preserve old reads
and writes through the support window. No automatic pre-migration copy is
made. Contraction stays blocked until old readers retire and a separate
review establishes recovery. CI checks the previous two releases against
synthetic data, interrupted backfill and an older reader.
