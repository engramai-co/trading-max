# ADR-0043: Local Upgrade Hashing, macOS Rollback Boundaries, and Launchd Log Rotation

## Status

Proposed

## Context

[deploy/macos/release-manager.py](../../deploy/macos/release-manager.py) and [deploy/local/upgrade.sh](../../deploy/local/upgrade.sh) handle upgrades, rollbacks, crash recovery, backup fingerprinting, and `launchd` standard-stream log rotation. Four subtle platform, security, and memory constraints shape those workflows:

- Rolling back SQLite databases destroys legitimate post-upgrade writes, and rolling back assistant preferences could silently re-enable revoked cloud consent.
- Pre-1.97.16 deployment records used a `preflight-backup` phase recorded before stopping any service.
- macOS `launchd` creates absent `StandardOutPath`/`StandardErrorPath` files with `O_CREAT | O_APPEND` at mode `0644` under the default `0022` umask.
- Whole-table base64+JSON serialization and whole-file `read_bytes()` during upgrade fingerprinting previously added >70 MiB over the `trading_max` import baseline (~137.5 MiB peak total).

## Decision

1. **Managed macOS rollback.** Restore the retained runtime, app pointer, LaunchAgents, environment and saved model integration and routing settings. Keep the current database, broker settings, jobs and Keychain. Migrations must remain readable by the previous release. Follow [managed host recovery](../../deploy/macos/README.md#rollback-and-recovery).
2. **Never roll back `assistant_preferences`:** Release-manager rollback deliberately leaves `assistant_preferences` untouched so revoking cloud Codex consent and switching to local Ollama can never be undone by a rollback (`test_rollback_readonly_and_toggles_preserve_56_while_release_manager_leaves_assistant_untouched`).
3. **Check recovery records before stopping services.** Verify the current rollback target. Reject retired runtimes, unknown services such as the former `backup` agent and records outside the recoverable phases. A completed rollback is terminal. A `preflight-backup` record has no cutover to undo.
4. **Log permissions and rotation.** Before stopping services, `Deployment.tighten_product_logs` tries to restrict existing owned, single-link product logs to at most `0600`. After stopping, rotation copies the active file's permission bits to an empty replacement and verifies them before the atomic swap. This keeps the path present when `launchd` reopens it. The reopen test preserves `0600`, while standalone rotation of a `0640` file preserves `0640` on both files. Rollback skips rotation.
5. **Local workstation recovery.** [Local upgrades](../../deploy/local/README.md#rollback-and-state-restore) keep online and quiescent backups. Use `--recover` for an interrupted upgrade. For an interruption before setup, the [compatibility check](0033-local-runtime-and-upgrade-invariants.md) uses the transaction's complete saved Python runtime when available. If compatibility cannot be established, leave services stopped and follow the recorded `--restore-backup` procedure.
6. **Streaming fingerprints.** Hash SQLite rows from both rowid and `WITHOUT ROWID` tables and read files in chunks. The original 21 MiB database and 24 MiB file measurement showed less than 1 MiB of additional peak RSS. Separately, `test_r3_p2_8_streaming_table_and_file_hashing_bounded_memory` requires the peak Python allocation measured by `tracemalloc` to stay less than 10 MiB above its import baseline.

## Consequences

- Operators rolling back from GPT-6.x to 1.97.10 with an explicit 6.x assistant selection must manually re-select a supported model in Settings; this is an accepted trade-off to guarantee revoked cloud consent is never silently restored.
- Destructive or backward-incompatible SQLite migrations require an explicit multi-release deprecation step.
- References: [test_macos_release_manager.py](../../hub/api/tests/test_macos_release_manager.py), [test_openai_gpt6_migration.py](../../hub/api/tests/test_openai_gpt6_migration.py), [test_local_upgrade.py](../../hub/api/tests/test_local_upgrade.py).
