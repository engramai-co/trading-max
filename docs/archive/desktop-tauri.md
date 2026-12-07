# Retired Tauri desktop App (historical summary)

**Status:** Retired on 5 December 2026. All public DMG installers, JSON manifests and signed Sparkle XML appcasts were withdrawn from GitHub. `apps/desktop` is frozen at `1.97.16` (tag `archive/tauri-final-2026-12`, commit `8228c54f`) and scheduled for deletion from `main`. Full unedited desktop RFCs, updater guides and scripts remain in Git history at that tag.

Active path: source deployment via [docs/installation/local-installation.md](../installation/local-installation.md) and [deploy/local/README.md](../../deploy/local/README.md), opened in a browser or installed as a PWA (Safari Add to Dock / Add to Home Screen).

## Summary of former architecture

1. **Shell & modes (`v1.9.0`–`v1.68.0` signed, frozen at `1.97.16`):** Tauri 2 / `WKWebView` Apple Silicon app (macOS 13.3+). Supported three explicit modes: connecting to an existing HTTPS Trading Max server, running a bundled local workspace (relocatable CPython 3.12 + Node 22 + Next.js standalone on free loopback ports), or an isolated synthetic demo under `demo/<version>/`. Failed remote connections never fell back to demo data.
2. **Trust boundary:** Remote WebView pages received zero Tauri commands, filesystem access or credential access. Only bundled local windows (`main` entry, `workspaces` picker, `settings`) invoked native commands. `connection.json` and `connection-status.json` were mode `0600` under `~/Library/Application Support/com.engram.trading-max.desktop-preview`. Local workspace credentials used Keychain service `com.engram.trading-max.workspace.<UUID>`.
3. **Multi-window surface handshake (`/api/desktop`):** Services returned `{ service: "trading-max-web", desktopPresentation: 1 }` to opt into `/desktop/*` routes and `app-chrome` Tailwind variants (currently still in `apps/web` until desktop removal lands).
4. **In-app updates (`v1.12.0`, Sparkle `2.10.0`):** Explicit user-triggered checks only (no background auto-update or silent install). GitHub release manifests matched asset name, version, arm64 architecture, bundle ID, Team ID `H757XFW8A9` and SHA-256 digests; Sparkle verified Ed25519 signatures on XML appcasts. Signing worked on a separate copy before notarisation (`apps/desktop/scripts/release_macos.py`, `package_macos.py`, `verify_distribution.py`).
5. **Pre-upgrade workspace recovery (`backend/src/trading_max/desktop_upgrade.py`):** Before opening a local workspace with a newer App version, copied the workspace (same filesystem volume, 300 s budget) into `workspace-recovery/<UUID>/<tx>/pre-upgrade` with `transaction.json`. On pre-commit failure, stopped child processes, restored in two phases and moved failed files to `failed-start`. Pre-1.97.16 releases used a `repository/` backup directory (removed in `v1.97.16`).

## Lessons retained for a future native SwiftUI client

- Separate binary update verification from local workspace schema/data recovery transactions.
- Separate remote connectivity, loaded WebView state and data freshness: a transient health-check failure must never close a loaded workspace or steal focus, and retained views must visibly disclose disconnection.
- Keep signing, notarisation and acceptance evidence outside Git; confirm an unlocked login keychain with a throwaway `codesign` probe before signing (`errSecInternalComponent` signals a locked keychain); never globally find-and-replace version strings across dependency locks.
- Resolve exact `.app` paths and PIDs during native QA when release/build/fixture bundles share a bundle identifier; verify Cmd-Q exit from process tables before UI probes that can relaunch the app.
- For uninstalling a previously installed Tauri App, see [local-installation.md#removing-a-former-tauri-desktop-app](../installation/local-installation.md#removing-a-former-tauri-desktop-app).
