# Desktop onboarding (retired)

The Tauri macOS desktop App was retired on 5 December 2026 and all desktop installers were withdrawn from `engramai-co/trading-max`. Do not use or direct users to a desktop installer.

- **Current installation and web app (PWA) guide:** [local-installation.md](local-installation.md)
- **Upgrades, rollback and uninstall:** [deploy/local/README.md](../../deploy/local/README.md)
- **Configuration and remote-update check** (omit `--check-updates` for an offline check; with it, runs `git ls-remote`): `uv run --package trading-max-backend trading-max doctor --check-updates`
- **Historical desktop notes:** [docs/archive/desktop-tauri.md](../archive/desktop-tauri.md)
