# Legacy onboarding archive and existing-install triage

The v1.8.0 source/agent onboarding documents were previously archived here when the Tauri desktop preview was the default entry. On 5 December 2026 the Tauri desktop App was retired and source installation was restored as the primary path:

- **Active installation guide:** [docs/installation/local-installation.md](../../installation/local-installation.md)
- **Local upgrades, rollback and uninstall:** [deploy/local/README.md](../../../deploy/local/README.md) (`deploy/local/upgrade.sh`)
- **Operator-managed macOS host:** [deploy/macos/README.md](../../../deploy/macos/README.md)
- **Retired agent skill (`trading-max-onboard`):** deleted and prohibited from activation. Full archived text (including the former runbook) remains at commit `683bae93`: `git show 683bae93:docs/archive/onboarding/agent-local-deployment-runbook.md`.

## Existing-installation triage (compatibility reference)

Before changing an existing checkout or state directory, inspect:

1. **Checkout & version:** `git status --short --branch`, `git rev-parse HEAD`, `cat VERSION`.
2. **Ports & process ownership:** `lsof -nP -iTCP:3413 -iTCP:8421 -sTCP:LISTEN` (plus owning PID/command).
3. **State root:** explicit `--state-root` or `TRADING_MAX_STATE_ROOT`, otherwise `~/Library/Application Support/Trading Max` (macOS) or `${XDG_DATA_HOME:-~/.local/share}/trading-max` (Linux).
4. **Files without printing secrets:** verify that `secrets/trading_max.env` exists with mode `0600` (the only file `doctor` checks for that mode), and that `trading_max.db` exists. `latest.json` appears only after the first published snapshot. **Never dump `secrets/trading_max.env`** (it holds internal Bearer write tokens and, on older hosts, any unmigrated provider credentials); inspect only needed non-sensitive fields.

Classify the host before acting:

- **Fresh:** no existing state and no listener on `3413`/`8421` — follow [local installation](../../installation/local-installation.md).
- **Known local installation:** run `uv run --package trading-max-backend trading-max doctor` (with the same `--state-root`; add `--check-updates` to compare with canonical `main` via `git ls-remote`), inspect `/health` and `/ready` JSON `status` and worker heartbeat, preserve existing state and credentials, and reuse any already-queued initial refresh instead of submitting a duplicate. Upgrade with `deploy/local/upgrade.sh`.
- **Occupied ports or unclear ownership:** identify the owning process and state root before stopping or replacing anything; stop and confirm if ownership or authorisation is unresolved.
- **Operator-managed host (`deploy/macos`):** uses `com.engram.trading-max-{api,web,worker}` (`personal_tailnet`). Do not run `deploy/local` setup or service installers against its state or services.

`doctor` verifies source, bootstrap and schema only. Runtime readiness means `/ready` JSON `status: ready`: a published snapshot, no `bootstrapError` and a healthy worker heartbeat. The user's confirmation of broker totals is part of first-install acceptance, separate from readiness.
