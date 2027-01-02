# Trading Max for iPhone

Open [TradingMax.xcodeproj](TradingMax.xcodeproj/project.pbxproj) in Xcode with
Swift 6. The internal app targets iPhone on iOS 16.4 or later. It shows the
portfolio value, searchable positions and global indices. Pull to refresh.
Expanding a position shows its cost, quantity, profit or loss and weight
when available. There are no trading, settings, broker sync or push controls.

## Offline reviewer demo

Trading Max is a read-only viewer for a self-hosted Hub. Reviewers can
use the sample without an account, private network or Hub address.

1. On an iPhone with no saved Hub session, enable Airplane Mode and turn off
   Wi-Fi. Leave the Hub address blank and tap **Explore sample portfolio**.
2. Check **Sample data** stays visible across all three tabs. Overview shows
   £10,000. In Markets, check Sample 100 (+1.25%) and Sample Volatility
   (-0.50 pts).
3. In Holdings, search for **Willow**, clear the search, then enter **JNR**.
   Willow Power should disappear. Expand
   Juniper Rail and check its £5,000 cost.
4. Tap **Done**. The welcome screen returns with the sample hidden and
   **Connect** disabled. Reopen the sample and check that Holdings shows
   both positions.

The demo uses fixed fictional figures. It never contacts a Hub, registers a
device or saves data. Refresh and device controls require a connected Hub.

## Connection and privacy

Use the private HTTPS **web origin** with no path or credentials. Keep the
Hub on loopback. The [native route](../../apps/web/app/api/ios/[...path]/route.ts)
requires the personal tailnet profile, successful host discovery, an allowed
non-loopback host and HTTPS forwarded by the private proxy. It is independent
of browser enrollment. A server without this route cannot connect the app.
No direct Hub fallback or HTTP redirect is allowed.

Connect registers the phone once via `POST /api/ios/v1/device-sessions`.
The [Keychain item](App/Device.swift) binds the origin to that session,
requires a passcode and user presence and stays on this device. If saving
fails, retrying the same origin reuses the pending session in memory. No
portfolio is requested until saving succeeds. Locking or connecting to a
different origin discards the pending session. The app sends
the iOS marker and the device bearer on reads. [ADR-0140](../../docs/adr/0140-device-sessions.md)
grants every device the same rights. The app and native route restrict the
operations available here.

The phone hides the portfolio on inactivity and locks on backgrounding.
Locking cancels the portfolio refresh, including pending retries. Unlock
reads the Keychain and fetches a fresh pair. While figures are visible, the
phone waits 20 seconds before each `GET /api/ios/v1/device-sessions` check.
Each request has a 15-second limit. A transient failure hides figures until
retry. A 401, a mismatched current ID or a missing entry for this session in
the active list clears local access and stops polling. Reconnecting requires
an explicit action. **Forget Hub** removes local access only. Revoke a lost
phone from another device and remove it from Tailscale. Offline devices
cannot be remotely wiped.

## Read contract

[HubModels.swift](HubModels.swift) projects the [Hub OpenAPI contract](../../contracts/openapi.json).
The app prefixes these Hub paths with `/api/ios`.

1. Read `GET /v1/snapshots/latest` once for `runId`.
2. Fetch `/v2/dashboard/lens/overview` and `/v2/dashboard/lens/holdings-positions`
   with `?detail=summary&run_id={id}`. Check both views and IDs before showing
   either. A missing holdings array means no positions.
3. Keep both decoded bodies and ETags in memory only. Revalidate matching
   Hub, session, view and run with `If-None-Match`. Reuse on 304, resolve a
   missing snapshot once on 404 and retain the session on 503.
4. Opening Markets requests `GET /v1/indices?scope=global` independently.
   Volatility changes are points. Other moves are percentages.

## Synthetic checks and packaging

Run in the repository root on macOS with Xcode. Regenerate types with
`uv run --frozen python tools/generate_ios_types.py` after contract changes.

```sh
uv run --frozen pytest hub/api/tests/test_ios_read_contract.py hub/api/tests/test_component_packages.py
npm --prefix apps/web test -- lib/ios-reader.test.ts
xcodebuild -project apps/ios/TradingMax.xcodeproj -scheme TradingMax \
  -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build
```

The [contract checks](tests/WorkspaceContract.swift) exercise enrollment,
offline retry, a late response after lock, unlock and revocation with
synthetic Hub responses and an in-memory store. The [component workflow](../../.github/workflows/component-packages.yml)
matches `ios-vX.Y.Z` to [Reader.xcconfig](Reader.xcconfig) and builds the
archived sources unsigned. It does not distribute an app.

Manual runs on `main` also test the archived [sample journey](App/UITests/SamplePortfolioTests.swift)
on a GitHub-hosted iPhone simulator with no Hub session. The test checks
the sample marker, portfolio total, signed index changes, ticker search
and expanded cost. It verifies that closing the sample returns to the
welcome screen and removes the holding. Reopening must reset the selected
tab, search and expanded cost. On iOS 17 or later, XCTest also audits
descriptions, traits and clipped text on all three sample tabs. A separate
test relaunches the app at four Dynamic Type sizes through the largest
accessibility setting and checks that the measured text grows on each tab.
Verify reading order separately on a device. Tag builds skip these tests.

## Device acceptance

Before external testing, record the build, device, iOS version, result and
any defects for each check. Use only synthetic accounts in review materials.

- Compare totals, positions and index units with the same synthetic Hub.
  Check large text, VoiceOver order, search, expansion and pull to refresh.
- Repeat lock, cancelled unlock, disconnect, retry and foreground recovery.
  Check the app switcher hides balances. Revoke while open and time the loss
  of access within 60 seconds. Verify another device still reads.
- Confirm signing, bundle identity, app icon, distribution eligibility,
  privacy disclosures and a reviewer-accessible isolated demo. Include
  support contact, build notes and reproduction steps without credentials.
  Keep personal account checks private. Submission and invitations require
  separate owner approval.
