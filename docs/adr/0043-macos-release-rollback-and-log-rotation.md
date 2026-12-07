# ADR-0043: Local Upgrade Hashing, macOS Rollback Boundaries, and Launchd Log Rotation

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

[deploy/macos/release-manager.py](../../deploy/macos/release-manager.py) and [deploy/local/upgrade.sh](../../deploy/local/upgrade.sh) handle upgrades, rollbacks, crash recovery, backup fingerprinting, and `launchd` standard-stream log rotation. Four subtle platform, security, and memory constraints shape those workflows:

- Rolling back SQLite databases destroys legitimate post-upgrade writes, and rolling back assistant preferences could silently re-enable revoked cloud consent.
- Pre-1.97.16 deployment records used a `preflight-backup` phase recorded before stopping any service.
- macOS `launchd` creates absent `StandardOutPath`/`StandardErrorPath` files with `O_CREAT | O_APPEND` at mode `0644` under the default `0022` umask.
- Whole-table base64+JSON serialization and whole-file `read_bytes()` during upgrade fingerprinting previously added >70 MiB over the `trading_max` import baseline (~137.5 MiB peak total).

## Decision

1. **Additive SQLite migrations preserved across rollback:** macOS release rollback restores only the previous application symlink, dependencies, environment file, and model-routing settings; `trading_max.db` stays intact so legitimate post-upgrade writes survive rollback. Schema migrations must remain additive and readable by the previous runtime (`SimulatedHost.migrate`).
2. **Never roll back `assistant_preferences`:** Release-manager rollback deliberately leaves `assistant_preferences` untouched so revoking cloud Codex consent and switching to local Ollama can never be undone by a rollback (`test_rollback_readonly_and_toggles_preserve_56_while_release_manager_leaves_assistant_untouched`).
3. **Treat legacy `preflight-backup` phase as a recovery no-op:** Because pre-1.97.16 records wrote `preflight-backup` before stopping any `LaunchAgent`, `--recover` treats `preflight-backup` as a no-op (unlike `backing-up`, which occurred after services stopped) (`test_recovering_an_older_record_never_restores_the_backup_agent`).
4. **Atomic `0600` placeholder swap for `launchd` log rotation:** Rotate active `launchd` standard-stream logs by atomically swapping in a pre-created empty `0600` placeholder inode before shifting archive slots, eliminating any world-readable `0644` creation window when `launchd` reopens the path. The real-`launchd` reopen test fixture intentionally omits `Umask` from its synthetic plist (unlike production plists, which enforce `Umask=0o077`) so `launchd` runs under the default `0022` umask and proves the placeholder preserves `0600` (`test_rotate_launchd_logs_keeps_open_writer_stream_lossless_and_fresh_launchd_file`, `_run_launchd_reopen_scenario`).
5. **Streaming backup and fingerprint hashing:** Stream SQLite table rows (`rowid` and `WITHOUT ROWID`) and binary files when hashing in [deploy/local/upgrade.sh](../../deploy/local/upgrade.sh). Streaming adds <1 MiB peak RSS over import baseline across a 21 MiB database and 24 MiB binary file (compared with >70 MiB / ~137.5 MiB total pre-fix), backing the `delta_mib < 10.0` regression test gate (`test_r3_p2_8_streaming_table_and_file_hashing_bounded_memory`).

## Consequences

- Operators rolling back from GPT-6.x to 1.97.10 with an explicit 6.x assistant selection must manually re-select a supported model in Settings; this is an accepted trade-off to guarantee revoked cloud consent is never silently restored.
- Destructive or backward-incompatible SQLite migrations require an explicit multi-release deprecation step.
- References: [test_macos_release_manager.py](../../services/api/tests/test_macos_release_manager.py), [test_openai_gpt6_migration.py](../../services/api/tests/test_openai_gpt6_migration.py), [test_local_upgrade.py](../../services/api/tests/test_local_upgrade.py).
