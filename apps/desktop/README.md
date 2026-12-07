# Trading Max desktop App (retired and frozen)

The Tauri macOS desktop App was retired on 5 December 2026. All public DMGs, manifests and signed appcasts were withdrawn from GitHub. `apps/desktop` is frozen at version `1.97.16` (tagged `archive/tauri-final-2026-12`), no longer tracks `VERSION`, is excluded from CI and Dependabot, and is scheduled for removal from `main`.

Do not build, extend or publish desktop packages.

- **Use Trading Max now:** install from source via [docs/installation/local-installation.md](../../docs/installation/local-installation.md) and open it in a browser or as a standalone web app (Safari **Add to Dock** on macOS 14+, **Add to Home Screen** on iPhone).
- **Upgrade or uninstall source installs:** [deploy/local/README.md](../../deploy/local/README.md).
- **Historical design notes:** [docs/archive/desktop-tauri.md](../../docs/archive/desktop-tauri.md).

Historical pre-signing install policy (reference only):

```sh
npm ci --prefix apps/desktop --ignore-scripts --no-audit --no-fund
```
