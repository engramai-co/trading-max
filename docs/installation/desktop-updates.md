# Desktop installation, updates and recovery

Trading Max 1.68.0 provides an Apple Silicon macOS App as a Developer ID
signed and Apple-notarized DMG. It requires macOS 13.3 or later. Get the package
and verification manifest from the [official release](https://github.com/engramai-co/trading-max/releases/tag/v1.68.0).
A GitHub source archive alone is not a desktop installer. The App's
**Settings → About & updates** distinguishes the two.

## Verified scope for 1.68.0

The signed App and final DMG passed Apple notarization, stapling, signature and
Gatekeeper checks.

Native acceptance on Apple Silicon macOS 26.7.3 used synthetic data and a private
older-version fixture built from the 1.31.0 source with its updater unchanged,
installed as Trading Max Preview.app.
That updater accepts a release manifest only when its `minimum_macos` reads
13.0. It recognised 1.68.0, whose manifest keeps that field and records the
13.3 floor in `minimum_system_version`.
Invalid signed feeds, modified archives, interrupted downloads and cancellation
left the installed application and its running services unchanged. The updater
downloaded the exact final 1.68.0 DMG and reached **Ready to Install**;
**Install and Relaunch** stopped the previous App and its runtime, and the
updated App reopened on the isolated demo with its overview loaded. The saved
connection and disabled auto-open preference were unchanged. All 27,653
installed file contents, modes and symlinks matched the accepted package;
signature, staple and Gatekeeper checks passed again. Quitting the updated App
with Cmd-Q stopped its owned services. After a relaunch, the workspaces window
opened in Simplified Chinese and listed the saved connection.

After publication, anonymous downloads of the DMG, manifest and appcast matched
the accepted local bytes. An installed 1.52.0 App discovered and downloaded the
public 1.68.0 update through App Settings, reached **Ready to Install** and
installed it through **Install and Relaunch**. Its connection preferences were
unchanged, signature and Gatekeeper checks passed, and it reconnected to its
saved HTTPS service.

Version 1.68.0 requires macOS 13.3 or later and brings the workspace's changes
since 1.52.0 to the App; the [changelog](../../CHANGELOG.md) lists them.

Version 1.52.0 names the App **Trading Max**, and the DMG contains
Trading Max.app. An installed App that updates itself keeps its file name: the
updater finds the new App by its bundle identifier and installs it in place, so
the menu bar, About and update windows read Trading Max while Finder, the Dock
and Spotlight keep the old name. To change it, quit the App and rename
Trading Max Preview.app to Trading Max.app in Finder. Data, saved connections,
Keychain items and later updates are unaffected. The acceptance covered this
in-place update and the new message a stopped service leaves, **The local
service stopped**.

Version 1.52.0 renames the App and changes nothing else in the workspace.
Version 1.51.0 brings the workspace's changes since 1.49.1 to the App. Every
chart reading is one card: the time, one leading figure and up to three rows
keyed to their lines, with candles led by the close and its change. Hover
cards, tooltips and help share one style, open from the keyboard and close with
Escape; on phones a reading appears as a strip and help as a bottom sheet.
Research covers stocks, ETFs and indices behind a single search field, indices
join the research list and ⌘K finds them. Searching a company by its Chinese
name finds its US listing. Markets index cards open the index chart, and fund
logos match each fund's issuer. Research model requests run through Pydantic
AI, and ChatGPT sign-in still uses a one-time code. Names are consistent
across the workspace and the App in British English.
Version 1.49.1 brings the workspace's changes since 1.47.4 to the App. Indices
open in Research with their history, constituents, breadth and contribution,
the funds that track them and your matching exposure; up to three matching
series can be compared, with a log scale, drawdown and rolling volatility.
ETF research shows tracking difference, with daily tracking charts where the
issuer's file is imported, and US peers can be researched before you add them.
Charts share one reading for pointer, touch and keyboard, mark your trades,
earnings, dividends and splits in an event track, and offer fullscreen and
local CSV or PNG export.
On phones, the overview leads with the period's move and its two largest
drivers. The connection-loss notice follows the App language and offers
**Reconnect** in place.
Version 1.47.4 brings the workspace's changes since 1.39.1 to the App. Markets
opens on a Global view with Regions and Sectors, and adds Europe, Taiwan, India,
Canada, Australia and China A, index breadth, VIX context, and trailing or
forward P/E history. The overview places today's change under period net P&L,
lets the sector card show any market, sizes the global map by MSCI ACWI weight
and lists every holding. ETF research follows the equity layout, with a daily
technical score, issuer-verified US reference ETFs and their option chains,
HSBC tracking difference and HMRC reporting status. With Alpaca connected, US
sector boards, breadth and US ETF history use Alpaca prices. Research headers
show a fund's closing date and daily change correctly.
Version 1.39.1 brings the workspace's changes since 1.34.0 to the App. The
overview puts today's move beside total value, groups holdings into stocks and
funds, and marks markets that are closed in today's change. The Markets page
(formerly Sectors) adds index cards for the major markets, Japanese sectors,
intraday and full-history index charts, and a Global view with global,
developed and emerging benchmarks, a world heat map and each market's
contribution to MSCI ACWI. Money & P&L reconciles opening value, net deposits,
net P&L and closing value; returns compare with VOO by default; risk shows
current and maximum drawdown over the full history. Investment Review opens
with recent decisions, notes unusually large moves without a trade, sustained
cash and weight drift, and compares how each recent fill changed the largest
holding, cash and US dollar exposure. Account updates no longer stop while a
Trading 212 pie waits to invest new cash.
Version 1.34.0 brings the workspace's changes since 1.31.2 to the App. Pages
refresh when a new snapshot is published and pick up a newer web version on the
next move to another page; reopening shows the latest figures with their
original data times while they refresh. Returns & Risk leads with period net
P&L. Trading 212 sync paces its requests to the broker's limits. The research
desk charts trailing P/E for US stocks and gives ETFs their own lenses, with
tracking and overlap readings in the overview and holdings details. App
Settings → General chooses the App language (Simplified Chinese by default),
and removed workspaces are marked unavailable.
Version 1.31.2 brings the workspace's changes since 1.31.0 to the App: a first
account sync accepts cash reserved for pending orders; uninvested pie cash
counts only when Trading 212's account total includes it, so account updates no
longer stop on pie cash; and the overview labels account cash 现金 (Cash).
It replaces 1.31.1, whose pie-cash handling could stop account updates.
Version 1.31.0 brings the workspace's changes since 1.29.3 to the App: the
Trading 212 connection form explains how to create a read-only API key for each
account; the demo labels its synthetic data and shows its snapshot date; the
welcome screen shows the App version in English when the system language is
English and in Simplified Chinese otherwise; Money & P&L leads with signed net
P&L, adds up opening value, contributions and P&L, and marks the worst
drawdown and its recovery; loading keeps the last complete figures in view;
holding details lead with market value, weight and gains, with UK pence quotes
shown in pounds; chart axis labels stay inside smaller windows; and research
keeps a dated record of analysts' estimates for held and watched securities.
Version 1.29.3 brings the workspace's changes since 1.29.0 to the App: the
overview reports whether each holding is a fund, including after an intraday
broker refresh; centred Chinese messages sit on their visual centre; Chinese
text spaces Latin letters and digits clearly and keeps short product names
together; old log files close when logging is reconfigured; and the PDF reader
used for fund documents includes security fixes.
Version 1.29.0 brings the workspace's changes since 1.28.0 to the App: today's
US sectors beside the period P&L on the overview; one holdings panel that pairs
a donut with weight, the latest move, unrealised P&L, technical score and model
upside; an attention list limited to data problems; YTD on the research price
chart; and sector boards that settle after a late start.
Version 1.28.0 brings the workspace's changes since 1.18.4 to the App: the
Markets page for the US, UK, Hong Kong and Korea; today's change first on the
overview; a decision review that scores same-day round trips and dividends,
adds market context and an optional AI review, and opens a recent decision
directly; and one price for each held security on the research desk.
Version 1.18.4 keeps the desktop connection screen to headings and choices,
switches its monogram correctly in dark mode, and stops App Settings from
leaving an "update window opened" note behind after the update window reports
an error.
Version 1.18.3 brings the workspace's recent changes to the App: a decision
review for each buy and sell, what moved the account today under the 1D figure,
conclusions first on the estimates and financial lenses, seven-day update
outcomes with their causes on the data page, phone layouts for monthly returns
and statements, faster first loads after each snapshot, and performance updates
that no longer fail at US session boundaries.
Version 1.16.1 shows real company and ETF logos, readable dates throughout
research and review, security previews on hover, trend bars in financial
statements and one-surface research and review summaries.
Version 1.15.8 lets the layout carry the explanation across the workspace, names
the dates covered by period P&L, aligns holdings totals with the overview, and
includes 1.15.7's honest data-status warnings and touch targets.
Version 1.15.6 replaces the App icon and in-app symbol with the solid T and M
monogram, and includes 1.15.5's reconstructed account history for collection
outages. Version 1.15.4 simplified short-range portfolio time axes, with compact
date or local-hour labels and a separate date/timezone context.

Since 1.15.3, the App keeps an already loaded workspace visible during connection
failures, marks it as reconnecting/offline and retries temporary network failures
with bounded backoff. A recovered health check does not reload the page or prove
that account data is fresh. HTTPS and service-identity checks remain enforced.

This is not fresh-OS or macOS 13 native UI acceptance, nor a new real-broker
first-sync test. New accounts still need a successful refresh, healthy worker
and readiness status, and the owner's confirmation of broker totals.

## Verified scope for 1.11.0

The release owner selected acceptance on the existing Mac. The actual notarized
DMG was installed with isolated App preferences, a new empty workspace and a
workspace created by the previous 1.10.0 App. Native first launch, upgrading,
recovery-point access, auxiliary/main window closure, Cmd-Q, reopening and
restoration of the original connection preferences passed. The installed package
also passed all 19 runtime checks, including failed-upgrade rollback, using
bundled Python/Node and a system-only PATH.

Native acceptance ran on Apple Silicon macOS 26.5.2. The package declares macOS
13.0 and every native component's deployment target and library paths were
verified; this is not a claim of a native UI test on macOS 13 or a freshly
installed macOS system. This installation run did not repeat real-broker first
sync. Each newly connected account still requires a successful refresh, healthy
readiness/worker status and the owner's balance confirmation.

## Obtain and install an update

Apps on older Macs can still show update and download options. Sparkle declines
installation if an update requires a newer macOS version, and the downloaded App
will not open on an older system.

1. Click **Check for updates** in App Settings. The explicit request goes only to the
   canonical `engramai-co/trading-max` GitHub release endpoints, without account,
   workspace, credential or saved-server information. There is no background poll.
2. A desktop download appears only when an official stable release contains the
   Apple Silicon DMG and matching verified distribution manifest. The App checks
   the manifest's digest, version, architecture, bundle ID, publisher, minimum
   macOS and agreement with GitHub's DMG size/digest. It rechecks the exact release
   when Download is clicked. The manifest keeps `minimum_macos` at 13.0 so Apps
   up to 1.67 can still validate it, and records the real floor in
   `minimum_system_version`. Source-only releases, incomplete uploads, mismatched
   metadata and older-than-installed packages do not offer a download.
3. On 1.12.0 or newer, **Update in the app** appears when the newer release also has
   a signed appcast. Sparkle shows the available update, verifies the download and
   asks to install/restart. Keep the App open while downloading; cancelling or an
   interrupted download leaves the installed version available. There are no
   automatic checks or silent installations.
4. For 1.11.0, or when using the manual fallback, download in the browser, quit Trading Max with **Cmd-Q**, and open the DMG.
   Drag the application to its existing installation location and choose Replace.
   Usually this is `/Applications`; preserve a custom location if used. Eject
   the DMG, then open the installed application rather than running from the image.
5. Open the same workspace or saved HTTPS service. An in-app restart reopens
   the active source without changing your saved startup preference. The bundle identifier stays
   unchanged, so App preferences and recent workspaces remain available. Local
   data and Keychain credentials live outside the application bundle.

The first upgrade from 1.11.0 is an explicit **manual signed-package update**;
it installs the updater needed for subsequent releases. The browser fallback
validates release metadata but does not inspect the browser’s downloaded bytes.
The in-app path verifies both the signed feed and the downloaded archive before
extraction and installation.
macOS checks the downloaded application through Gatekeeper; do not bypass a
signature, damaged-app or unverified-developer warning. Re-download from the
official release and report the exact warning instead. Advanced users can compare
the displayed SHA-256 with the downloaded DMG using `shasum -a 256`.

The current query searches the newest 30 releases and reports that scope when no
desktop package is available. Repository and desktop versions can differ. A
same-version desktop package can be downloaded again; a newer local build is never
offered an older package. Failed checks do not disable portfolio use. The offline
**Help & recovery** page remains available from App Settings.

## If the upgraded application fails

- **Before replacing the App:** an interrupted download, cancelled update or
  signature failure leaves the installed application in place. Retry from App
  Settings or use the official DMG. Do not bypass verification warnings.
- **First local startup of a newer version:** the existing upgrade guard copies
  the workspace before starting the services against an existing database.
  Startup/migration failure stops owned processes and restores the copy.
  Failed-start files are retained separately. A successful start deletes the copy.
- **Interrupted recovery:** reopening the same workspace resumes its recovery
  journal before compatibility inspection. A missing copy,
  changed workspace identity or a conflicting active process prevents destructive
  moves and produces an error. Preserve both the workspace and recovery directory.
- **After a successful upgrade:** later records are not automatically rewound.
  Do not use an older App on a newer workspace or manually replace its database.
  The workspace guard does not replace the application binary. Recovering a
  previously committed workspace is a separate, deliberate restore operation.
- **Remote mode:** upgrading the client never upgrades, migrates or restarts the
  remote service. Connectivity recovery and server recovery are separate operations.

For the selected local workspace, **Help & recovery → Show recovery data in Finder**
opens its existing recovery directory. It does not create, restore or delete data.
The directory is under the App's Application Support folder at
`workspace-recovery/<workspace UUID>`; `transaction.json` records the latest
upgrade state, `<transaction UUID>/pre-upgrade` holds the copy during an upgrade,
and a failed attempt can leave `<transaction UUID>/failed-start`. Releases before
1.97.16 also left a `repository` folder of older recovery copies. These are
private financial records, not files
to upload to a public issue. The current recovery path requires the workspace and
recovery directory to be on the same filesystem volume.

## Uninstall and retain data

Quit the App and move its `.app` bundle to Trash. This stops only its owned local
services. It leaves the user-selected workspace, App preferences, recovery data
and Keychain credentials intact. A remote server continues independently.

Reinstalling the same application identity can reopen these workspaces. Complete
data erasure is separate from uninstall. Remove only the workspaces and recovery
data you intentionally no longer need.
Manage account credentials from the workspace's connection settings or Keychain
Access (`com.engram.trading-max.workspace.<UUID>`). Removing only the application
does not revoke broker API keys. Generic application cleaners can remove recovery
information, so they are not part of this update/uninstall procedure.

Local collection requires the App to be running on an awake, connected Mac.
Quitting, sleeping and shutting down pause it. A remote server owns its own
collection schedule. Neither the installation nor an update installs a hidden
login/background collector.

## Report a problem

Use the [project issue tracker](https://github.com/engramai-co/trading-max/issues)
for a non-sensitive report with the App version, macOS version, local/remote mode,
time and visible error. Redact personal hostnames and balances from screenshots.
Do not attach keys, broker exports, full workspaces or raw recovery/log directories.
For suspected security problems use [SECURITY.md](../../SECURITY.md).

## Maintainer distribution gate

An iOS/TestFlight signing setup confirms Developer Program access, but its cloud
signing certificate is not a local macOS Developer ID Application identity.
Use the existing organization to provision the appropriate identity. Signing keys
stay in Keychain or the release system's secret manager, never this repository.

1. Build the locked desktop payload and application as documented in the
   [desktop build guide](../../apps/desktop/README.md), then follow the signing
   commands below. The packager inventories every Mach-O file, including native
   Python/Node extensions, and signs them individually before sealing the App.
   It enables Hardened Runtime, gives only Node its JIT entitlement, and verifies
   the team, timestamp and entitlements after signing. It does not use `--deep`
   for signing or weaken library validation.
2. Notarize and staple the App, package it in a signed DMG, then notarize and staple
   that DMG. The package must retain the current bundle identity, contain only the
   intended Apple Silicon application, and match `VERSION` and its bundled runtime.
3. Run the verifier on the **actual DMG**, outside Git:

   ```sh
   uv run --frozen python apps/desktop/scripts/verify_distribution.py \
     /absolute/output/trading-max-vX.Y.Z-macos-arm64.dmg \
     --output /absolute/output/trading-max-vX.Y.Z-macos-arm64.json
   ```

   It verifies the DMG and mounted App signatures, expected Developer ID team,
   Hardened Runtime, stapled notarization, Gatekeeper assessment, architecture,
   identity and runtime version. It mounts read-only, detaches on failure and
   writes a manifest only after all checks pass. Existing output is not overwritten.
4. Finish installation/onboarding and upgrade/window-lifecycle acceptance on the
   actual package. Record the host, isolation, real-account checks and untested
   coverage. For 1.11.0 use the release owner's accepted same-Mac scope above;
   future untouched-host or minimum-OS tests must be recorded separately.
   **Generating a manifest alone is not installation acceptance.**
5. Attach the verified DMG, JSON and signed appcast to the same stable `vX.Y.Z`
   GitHub release; publish DMG first, JSON second, and XML last. Do not overwrite published assets.
   A partially published pair is not offered as an update. Check both GitHub asset
   digests and exercise the App's download action against the published release.

The JSON is release evidence authenticated by the canonical GitHub HTTPS origin.
The in-app path additionally requires the Ed25519-signed XML feed and archive.
See the [trust and recovery design](../architecture/desktop-in-app-updates.md).

### Reproducible signing and notarization

Use the certificate fingerprint from `security find-identity -v -p codesigning`.
It must be a **Developer ID Application** identity for the expected team; a
development or TestFlight certificate cannot replace it. The private key remains
in Keychain. Use a new output directory outside the checkout for each candidate;
the scripts refuse to replace an existing output or modify the input App.

```sh
uv run --frozen python apps/desktop/scripts/package_macos.py prepare \
  --app '/absolute/build/Trading Max.app' \
  --output /absolute/output/release-candidate \
  --identity DEVELOPER_ID_CERTIFICATE_SHA1
```

This produces the signed App, a ZIP for Apple's notarization upload and a small
`signing-result.json`. It does not submit or publish anything. To test Hardened
Runtime locally using an existing **Apple Development** identity, add
`--internal-rehearsal`; that mode emits no upload ZIP and cannot produce a public
DMG or a verified release manifest. Test the copied runtime using the packaged
harness before moving to a real Developer ID candidate.

The payload builder selects hash-verified macOS 13.3-compatible Python wheels,
with source builds disabled. Signing and final DMG verification also inspect
every native component's arm64 deployment/load commands. A dependency requiring
newer macOS, or loading an absolute library outside Apple's system directories,
stops the release even when the outer App declares macOS 13.3. A successful launch
on a newer development Mac alone does not establish minimum-OS compatibility.

Create a named `notarytool` profile in Keychain using its secure interactive
prompt. The account holder enters the credential locally; do not put a password
in command arguments, shell history, source, screenshots or chat. If an appropriate
profile already exists, reuse it. For Apple ID authentication:

```sh
xcrun notarytool store-credentials TradingMax \
  --apple-id YOUR_APPLE_ACCOUNT_EMAIL --team-id H757XFW8A9
```

The prompt expects an Apple app-specific password. Store it in Keychain rather
than a release script. Submission commands use only the non-secret profile name:

```sh
xcrun notarytool submit /absolute/output/release-candidate/trading-max-vX.Y.Z-macos-arm64-app.zip \
  --keychain-profile TradingMax --no-s3-acceleration --no-wait --output-format json
xcrun notarytool info APP_SUBMISSION_UUID --keychain-profile TradingMax --output-format json
```

Save the submission UUID with the private release evidence. Check an existing
submission until its status is `Accepted`; a timeout or `In Progress` is not a
rejection and must not trigger duplicate uploads. If a submission command ends
without a usable UUID, inspect `notarytool history` before submitting again.
An explicit `abortedUpload` error is different: Apple can create a history entry
before the archive finishes uploading. An `In Progress` entry alone does not
prove that upload completed. Preserve the failure and use a bounded retry with
`--no-s3-acceleration` when the accelerated multipart transfer timed out. Track
the new successful upload receipt separately; do not wait indefinitely on the
incomplete upload's UUID or keep resubmitting a successfully uploaded archive.
An `Invalid` result stops the release; inspect Apple's log, fix the candidate and
start a fresh output directory. Do not bypass notarization or Gatekeeper.

After the App submission is accepted:

```sh
xcrun stapler staple '/absolute/output/release-candidate/Trading Max.app'
uv run --frozen python apps/desktop/scripts/package_macos.py dmg \
  --app '/absolute/output/release-candidate/Trading Max.app' \
  --output /absolute/output/release-candidate/trading-max-vX.Y.Z-macos-arm64.dmg \
  --identity DEVELOPER_ID_CERTIFICATE_SHA1
xcrun notarytool submit /absolute/output/release-candidate/trading-max-vX.Y.Z-macos-arm64.dmg \
  --keychain-profile TradingMax --no-s3-acceleration --no-wait --output-format json
xcrun notarytool info DMG_SUBMISSION_UUID --keychain-profile TradingMax --output-format json
```

The DMG stage checks the App's signature, staple and Gatekeeper assessment first.
Once the DMG submission is also accepted, staple the DMG and run
`verify_distribution.py` as shown above. Keep all outputs outside Git. Complete
the final installation acceptance before attaching the DMG/manifest pair to a
public release. The packager never installs, auto-publishes or changes a server.

References: [Apple Developer ID certificates](https://developer.apple.com/help/account/certificates/create-developer-id-certificates/),
[Apple notarization](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution),
and [Tauri macOS signing](https://v2.tauri.app/distribute/sign/macos/).

## Resumable release driver

Use the maintainer Mac’s existing Developer ID, notarization profile and Sparkle
Keychain identity. The SDK is pinned in `apps/desktop/sparkle.lock.json`; its
`generate_keys --account ACCOUNT -p` command prints only the public key. Preserve
the existing signing identity: do not regenerate it for each release or export
its private key to CI. No runner, background service or new network port is needed.

From a clean source commit after the contribution checks:

```sh
uv run --frozen python apps/desktop/scripts/release_macos.py prepare \
  --work-dir /absolute/private/release-candidate \
  --identity DEVELOPER_ID_CERTIFICATE_SHA1 --notary-profile TradingMax \
  --python-home /absolute/standalone/python --node /absolute/node-22/bin/node
uv run --frozen python apps/desktop/scripts/release_macos.py status \
  --work-dir /absolute/private/release-candidate
uv run --frozen python apps/desktop/scripts/release_macos.py resume \
  --work-dir /absolute/private/release-candidate
```

Pending notarization is a saved stage, not a failed build. Resume follows the
same UUID and never reuploads a confirmed submission. `--wait-seconds` optionally
waits for a bounded period; the default returns immediately when Apple is pending.
Ambiguous uploads retain their receipt and require reconciliation with Apple’s
history; Invalid submissions retain their rejection log. Start a new candidate
after changing source. Interrupted completed stages are retained and verified.

The final automatic stage produces a signed appcast and stops before publication.
Record native acceptance in a private JSON file containing `version`, the exact
DMG `sha256`, `host`, a path/description in `evidence`, and boolean `checks` for
`native_install`, `update_success`, `download_interrupt`, `signature_rejection`,
`install_cancel_or_failure`, `runtime_shutdown` and `relaunch_preferences`. These
are recorded test results, never assumed defaults. Preserve screenshots and
state/file comparisons, and distinguish a synthetic predecessor from a released
App. Do not mark an untested item true.

After the normal main workflow creates the matching source tag/release:

```sh
uv run --frozen python apps/desktop/scripts/release_macos.py publish \
  --work-dir /absolute/private/release-candidate \
  --acceptance /absolute/private/native-acceptance.json
```

Publication checks the source tag tree, all local hashes, signatures and exact-DMG
acceptance. It verifies GitHub’s asset digests after uploading. Rerunning reuses
matching assets and refuses conflicting names. Final public-download/native
checks remain separate from that API-level verification.
