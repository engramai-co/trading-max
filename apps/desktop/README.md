# Trading Max desktop App

The Trading Max App for Apple Silicon Macs (macOS 13.3 or later).
It can connect to an existing Trading Max HTTPS service in a Tauri 2 / WKWebView
window, or run the bundled web app and typed API with an explicitly selected
local workspace. A separate synthetic demo remains available. Connecting to
the owner's existing service does not migrate or reconfigure that service.

## Workspace entry

The bundled entry follows the accepted onboarding direction: create a local
workspace, open an existing workspace, or connect to an existing HTTPS service.
Create chooses a parent folder and creates a private named workspace; Open
inspects an existing desktop workspace. The App starts an empty workspace into
Settings, where the existing test-before-save account UI leads to first-sync
progress and an explicit balance check. Read the [current onboarding guide](../../docs/installation/desktop-onboarding.md).

A saved HTTPS service and up to eight local workspaces appear as recent entries.
**File → Switch workspace…** (`Cmd-Shift-O`) opens a compact picker; first launch
retains the full welcome screen. **Trading Max → Settings…** (`Cmd-,`) opens a
separate App settings window with General, Current workspace, About & updates,
and Help & recovery.
Closing either auxiliary window keeps the main workspace open. The separate local demo is a
temporary action: opening it does not overwrite the persisted server profile or
its auto-connect preference. Quit/reopen restores the saved service choice.

The latest published signed desktop release is **1.68.0** (desktop releases are
currently paused, see [desktop onboarding](../../docs/installation/desktop-onboarding.md)
and [desktop updates](../../docs/installation/desktop-updates.md)). Source builds
from this checkout take the native shell and packaged web/API version from
[`src-tauri/tauri.conf.json`](src-tauri/tauri.conf.json),
[`src-tauri/Cargo.toml`](src-tauri/Cargo.toml), and
[`package.json`](package.json), kept aligned with [`VERSION`](../../VERSION).
Remote mode still renders the selected service's own web release. Both modes
retain their existing permission and process boundaries.

## Connect to an existing service

Open **File → Switch workspace…** (`Cmd-Shift-O`) and choose **Connect to existing
service**. Enter a display name and an HTTPS root URL, test the connection, then
save and open it. A Tailscale hostname works when this Mac is already connected
to the appropriate tailnet. No broker key or internal API token is needed on
the client. The web service retains its existing permissions.

App Settings and the workspace picker are bundled local windows, available even
when the server is offline. General changes only this Mac's saved auto-open
preference. Current workspace names the active data source independently of the
saved startup service. Workspace settings, sync activity and imports open separate
service-owned windows, accessible through the File/Workspace menus and compact
sidebar controls. Merely opening them does not write server configuration or start
another runtime. Cmd-Option-comma opens workspace settings; Cmd-Shift-J opens
activity. The selected service must advertise `/api/desktop` presentation version 1
for the focused desktop layout; older services keep their original website.
See the [surface architecture](../../docs/architecture/desktop-ux-surfaces.md).
Remote mode does not start bundled Node, Python or collection processes.
Closing this App does not stop or change the remote server. Local demo remains
an explicit choice; failed remote connections never fall back to mock balances.

The native client verifies normal system TLS trust and identifies the backend
through the existing read-only `/api/backend/health` route. Redirects, credential
URLs, non-HTTPS endpoints and oversized responses are rejected. Availability is
checked every 45 seconds while connected. From 1.15.3, checks share an HTTP
connection pool with a 15-second connect timeout and a 30-second request limit;
remote page loading gets up to 90 seconds. Initial transient failures retry after
5, 15, 30 and then 60 seconds; established connections use 15, 30 and then 60
seconds. Further attempts remain 60 seconds apart until cancelled or switched.
Permission, invalid-service and non-transient TLS errors require manual attention.
An already opened workspace and its auxiliary windows stay available with a native
connection notice; recovery does not navigate, reload or steal focus. Previous
probe results are cleared on failure. App Settings distinguishes the retained page
from a currently connected service. Cancelling invalidates pending attempts.
Degraded worker state remains separate from connectivity. Initial connection and
page-load failures retain retry, settings and browser actions. Only already loaded
content is retained: this is not an offline portfolio copy or a guarantee that
data has refreshed.

The selected profile is stored as mode-0600 `connection.json` in the App data
directory. It contains mode, name, URL and auto-connect preference. A separate
mode-0600 `connection-status.json` contains bounded connection diagnostics,
never account payloads or credentials. Personal hostnames are not embedded in
source or the distributable. Remote pages receive no native commands or
capabilities; only the exact selected origin is displayed in the workspace.
External links open in the system browser. Preferences and the connection menu
remain available independently of the remote webpage.

## What is included

- Node 22, the Next.js standalone server, standalone Python 3.12, locked Python
  dependencies, SQL migrations, and the existing API/application code.
- In local demo mode, synthetic account, history and research fixtures. They are **not real
  broker balances or market prices**. Search and price-chart adapters are local
  synthetic implementations for the demo's BE instrument.
- A native startup screen, retry after a service failure, single instance behavior
  and an owned-process supervisor. Closing the window or pressing Cmd-Q quits this
  App and its services. Keeping a hidden collector running is a later step.

No developer tools are needed on the destination Mac. Both services bind only to
`127.0.0.1` on available ports; normal browser/production ports are not taken over.
The browser app receives no native filesystem, shell or credential capabilities.

## Data and ownership

App preferences and demo state use
`~/Library/Application Support/com.engram.trading-max.desktop-preview`.
Real account state lives exclusively in the user-selected workspace folder. Its
`trading-max-workspace.json` stores a UUID, name, format and application version;
Keychain uses `com.engram.trading-max.workspace.<uuid>`. A separate confirmation
receipt records the checked snapshot and connection revisions, not secrets.
The App does not import or modify an existing source-deployment root.
The directory must have the App's identity marker; an unknown existing
directory is rejected. Synthetic state is seeded once per App version from the
bundled build-date fixtures and survives reopening that version.
Deleting the App leaves this data in place.

In local demo mode, the supervisor clears inherited configuration and secrets, uses a separate
credential namespace, supplies an empty credential store, disables schedules and
rejects API mutations. It never opens the ordinary Trading Max state directory.
Bundled stock prices and search use synthetic adapters. Python socket connections
to external hosts are rejected as an additional guard, not as an OS-level network
sandbox (native libraries and the webview are separate network clients).

`logs/launcher.log`, `logs/api-process.log` and `logs/web-process.log` in the App's data
directory contain startup diagnostics. Process logs are replaced on each launch.
`runtime-status.json` records readiness and owned process IDs; it contains no API
token. Next's generated standalone entry uses its bounded in-memory cache and
disables fetch/image disk caches so navigation cannot invalidate the signed app.
The packaging step checks the generated entry contract and fails on an unknown
format. Persistent application state stays outside the bundle.
The native shell creates a dedicated process group, and every subprocess
watches its parent. Process cleanup never searches by executable name or port.

## Build on an Apple Silicon Mac

Use Node 22, uv, Xcode, and Rust 1.88 or newer (CI tests Rust 1.94.1).
From the checkout root:

```sh
uv sync --all-packages --group dev --frozen
npm ci --prefix apps/web --ignore-scripts --no-audit --no-fund
npm run build --prefix apps/web
npm ci --prefix apps/desktop --ignore-scripts --no-audit --no-fund
uv run --frozen python apps/desktop/scripts/prepare_sparkle.py
uv run --frozen python apps/desktop/scripts/prepare_payload.py \
  --python-home /absolute/path/to/standalone/cpython-3.12-macos-aarch64 \
  --node /absolute/path/to/node-22/bin/node
npm run build --prefix apps/desktop
```

`--python-home` must be a **relocatable standalone CPython distribution**, not a
venv or a Homebrew interpreter linked against libraries on the build machine.
Payloads and build output are ignored by Git. The bundle is written to
`src-tauri/target/release/bundle/macos/Trading Max.app` under this directory.
Record the runtime provenance and hashes with the final artifact; the package's
`runtime/build-info.json` records the base application revision and Node checksum.
Python dependencies use hash-verified wheels for Apple Silicon macOS 13.3,
regardless of the build Mac's OS. Source builds are disabled so they cannot
silently introduce a newer deployment target. Before signing and again inside
the final DMG, every native component is checked for arm64 code, a compatible
minimum macOS version and external non-system absolute library paths.

## Verification

```sh
uv run --frozen ruff check apps/desktop/scripts apps/desktop/tests
uv run --frozen ruff format --check apps/desktop/scripts apps/desktop/tests
python3 -m unittest discover -s apps/desktop/tests -v
cargo test --manifest-path apps/desktop/src-tauri/Cargo.toml --locked
cargo clippy --manifest-path apps/desktop/src-tauri/Cargo.toml --locked --all-targets -- -D warnings
cargo fmt --manifest-path apps/desktop/src-tauri/Cargo.toml --check
node --check apps/desktop/splash/app.js
node --check apps/desktop/splash/settings.mjs
node --test apps/desktop/tests/*.test.mjs
python3 apps/desktop/scripts/validate_runtime.py \
  apps/desktop/payload /absolute/path/outside/checkout/runtime-checks.json
```

The harness also suspends each owned API/web process to test sustained liveness
failures and cleanup, then creates a real-mode empty workspace with no credentials, verifies
Settings remains accessible while data readiness is false, rejects premature
refresh/confirmation, tests ownership and reopening, and checks no demo data was
seeded.

The integration harness launches the real packaged runtimes with a fresh HOME,
system-only PATH, synthetic state and paths containing spaces. It probes page
responses, history data, occupied ports, duplicate ownership, rejected mutations,
normal shutdown, killed children and a killed supervisor. HTTP response timing is
not a measurement of a rendered WebView screen. The harness also checks every
runtime file before and after use, including a company-logo request that exercises
Next's fetch cache. Inspect the actual .app separately. The 1.11.0 release owner
selected same-Mac isolated-profile installation acceptance; this does not claim
an untouched macOS installation or a UI test on the minimum supported OS.
See the [recorded scope](../../docs/installation/desktop-updates.md#verified-scope-for-1110).

The original existing-server follow-up was accepted on the owner's Mac on 2026-09-21:
eight native unit tests and five supervisor tests passed, as did Clippy and the
release bundle signature check. The installed App remembered the HTTPS service
on reopening; native Settings, the read-only connection test, invalid-address
feedback, network-failure retry and explicit demo/remote switching were exercised.
Switching back to remote stopped all three owned demo processes. With the client
quit, the unchanged remote worker completed its next scheduled 600-second live
collection. Evidence and real-account screenshots are kept outside the repository.
This verifies the desktop connection path, not public distribution or every
production page. See [desktop UX surfaces](../../docs/architecture/desktop-ux-surfaces.md)
for the subsequent App settings/workspace-picker separation and its acceptance scope.

For a local investigation of a WebView rendering problem, build with
`npm run build --prefix apps/desktop -- --features diagnostics`. This opt-in build
opens Web Inspector. Rebuild without the flag for the distributable. The main
window is created visible, centered, and explicitly focused. Creating
it hidden and immediately showing it can leave the replacement WKWebView page
marked as hidden on macOS, postponing rendering and chart initialization.
Startup must render without requiring a manual window resize. Opening a
temporary demo reveals the workspace just as a saved connection does, without
persisting the temporary selection.

## Recovery and version checks

Local runtime liveness checks run every 15 seconds with a two-second timeout.
The bundled entry and portfolio use separate WebViews. The entry never navigates
to HTTP; failures reveal its existing local controls, even when the portfolio
WebView cannot load. Only bundled entry, picker and settings surfaces accept native commands.
Four consecutive misses for either service stop the owned pair and return to the
native recovery screen. A healthy HTTP API with no first snapshot is responsive,
not a process failure. Local recovery preserves the folder and credentials, and
browser actions target only the active workspace/service rather than a saved
but inactive server profile. Technical startup details are collapsed by default.

Native Settings explains local versus remote collection and can reveal the
selected local folder. **About & updates** separately checks the newest repository
release and available desktop packages among the latest 30 releases, only when
clicked. API responses have bounded time/body and no redirects; distribution
manifests allow only HTTPS redirects to GitHub's release-asset host. Package
metadata must match the exact official asset names, version, architecture,
publisher, bundle ID and digests. The download action rechecks the release and retains manual DMG installation.
For newer releases with a signed appcast, **Update in App** opens Sparkle’s native
consent, download, verified installation and restart window. It cannot install
silently, downgrade or update Mac mini. Workspace migration retains its separate
startup recovery guard. No account, workspace
or saved-service address is sent, and remote pages receive no native permission.

**Help & recovery** is bundled and works offline. It explains installation,
workspace recovery, uninstall/data retention and local collection limits; a
selected local workspace can reveal its existing recovery folder without writing
or deleting files. See [desktop updates and recovery](../../docs/installation/desktop-updates.md)
for the user procedure and the maintainer DMG verification gate.

The same guide documents `scripts/package_macos.py` for signing each native
runtime component and assembling the DMG. It works on a separate copy, keeps keys
in Keychain and refuses to overwrite earlier candidates. The explicit internal
rehearsal mode can exercise Hardened Runtime with a development certificate; it
does not produce a public distribution.

## Distribution gate

The default source build uses ad-hoc signing. Public preview artifacts go through
the separate Developer ID signing, App/DMG notarization, distribution verification
and actual installation acceptance workflow. Do not treat a local source build
as the verified public installer. 1.11.0 uses manual DMG installation. Install the first updater-enabled release
once from its DMG; later versions support explicit in-app updates with signed
feeds and packages. Background checks and silent installation remain disabled. Record installation and window-lifecycle acceptance separately
from each account's first-sync balance confirmation. The former source/agent onboarding
documentation is [archived](../../docs/archive/onboarding/README.md); the current
entry and capability status are in [desktop onboarding](../../docs/installation/desktop-onboarding.md).

Architecture and acceptance scope: [desktop preview RFC](../../docs/architecture/desktop-preview-rfc.md).

## Local workspace upgrade safety

Starting a newer App version now creates a verified, deduplicated recovery
snapshot before starting services against an existing workspace. The supervisor
keeps ownership of the same runtime lock, commits after startup checks, and
restores a failed pre-commit startup with a resumable journal. Failed-start files
are retained separately; credentials and saved server connections are untouched.
Same-version reopens do not create additional copies. Recovery remains available
through the existing retry screen; no desktop navigation changes are included.

See [upgrade recovery](../../docs/architecture/desktop-upgrade-recovery.md) for
failure, storage and compatibility boundaries. Signed public DMGs were added
in 1.11.0. The [in-app update design](../../docs/architecture/desktop-in-app-updates.md)
separates binary replacement from this workspace transaction. See the
[release driver](../../docs/installation/desktop-updates.md#resumable-release-driver)
for local signing, resumable notarization and gated publication.
