# Deployment profiles

Start new installations with [local installation](../docs/installation/local-installation.md) (the Tauri desktop App was retired on 5 December 2026).

| Directory | Audience | Network boundary | Entry point |
|---|---|---|---|
| `local/` | Local single-user workstation (foreground or macOS login services) | Loopback only (`127.0.0.1`) | `trading-max onboard`, `deploy/local/start.sh`, `deploy/local/upgrade.sh` |
| `macos/` | Operator-managed unattended macOS host | Loopback services; optional private reverse proxy (Tailscale) | `deploy/macos/deploy.sh <40-char main SHA>` |

`deploy/local` never invokes `deploy/macos` or opens a LAN/public listener. `deploy/local/upgrade.sh` (from `v1.97.19`) handles in-place release-tag upgrades, pre/post-stop backups, rollback and uninstall; see [deploy/local/README.md](local/README.md).

`deploy/macos/deploy.sh` is CI-provider neutral: it accepts only a full commit SHA reachable from `origin/main`, builds in a separate release directory from locked dependencies, runs additive schema migrations, verifies readiness and rolls back on failure. It is an operator tool, not a generic local updater; see [deploy/macos/README.md](macos/README.md).
