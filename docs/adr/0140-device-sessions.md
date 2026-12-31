# ADR-0140: Shared browser and iOS device sessions

## Status

Accepted. Browser adoption is opt-in. The [iPhone reader contract](../../apps/ios/README.md) uses the same sessions.

## Context

[Hub configuration](../../hub/api/trading_max_api/config.py) requires
`TRADING_MAX_API_TOKEN` in production. [Write authorization](../../hub/api/trading_max_api/routes/dependencies.py)
uses that bearer for every browser by default. Rotating it affects everyone.

Tailscale sharing controls remote admission. Keep the Hub on loopback,
[Hub guards](../../hub/api/trading_max_api/app.py), [proxy checks](../../apps/web/lib/backend-proxy.ts)
and separate admin authentication. All admitted devices can read, chat,
change settings and manage sessions. Keep ChatGPT login and provider
credentials independent. No user directory or roles.

## Decision

- On first open, enroll silently through the existing private entry point or
  local installation. [POST /v1/device-sessions](../../hub/api/trading_max_api/routes/device_sessions.py)
  takes JSON `client` (web or ios) and a display label. Reject cross-site
  browser requests. The label and client type confer no privileges.
  A future passkey may simplify login and is always optional.
- Return 201 with metadata and a fresh opaque 256-bit token once.
  [Product SQLite](../../hub/backend/migrations/0033_device_sessions.sql)
  stores random `id`, `client`, `label`, unique `token_sha256` and UTC
  timestamps `created_at`, `expires_at` (90 days later), nullable `revoked_at`.
  Never log tokens or put them in URLs.
- Use `Authorization: Bearer <token>` to the Hub. Each protected request
  makes one short WAL read by indexed digest. No authorization cache,
  activity writes or migrations on the request path. Missing, forged,
  expired and revoked credentials return 401. Storage failures return 503.
  Never replay writes. A browser with no cookie enrolls on opening the app.
- The [web endpoint](../../apps/web/app/api/backend/device-sessions/route.ts)
  sets a host-only HttpOnly SameSite=Strict cookie. Use Secure and the
  `__Host-` prefix on HTTPS. Plain HTTP is limited to loopback.
  [Next.js](../../apps/web/lib/backend.ts) checks browser origin and fetch
  metadata on writes and sends only the current session as a Hub bearer.
  This keeps the Hub's loopback origin checks and native API intact.
  Never relay arbitrary Cookie, Authorization or Set-Cookie headers.
- The [active page](../../apps/web/ui/device-session.tsx) rechecks every
  12 seconds, on resume and after a 401 from the workspace API. A 401 from
  the session check expires the cookie, covers the workspace and clears
  cached portfolio data and research drafts, including in-memory drafts.
  Transient errors leave the cache intact. Reopening can enroll
  again. An offline or suspended device cannot be wiped remotely.
- `GET /v1/device-sessions` lists active metadata and identifies this session.
  `DELETE /v1/device-sessions/{session_id}` commits revocation before 204.
  The next protected request fails. In-flight work may finish. A lost
  device can enroll again while admitted. Revoke its session and remove
  the device from Tailscale.
- While stopped, verify the restored database, then clear all sessions
  in one transaction before reopening. [Local restore](../../deploy/local/upgrade.sh)
  records this step in the existing swap intent so retry can repeat the
  deletion after the database fingerprint changes. The checkout and staged
  state journals share the restore transaction ID and commit references.
  After a terminal upgrade or restore, both start a new transaction at the
  current checkout commit. Conflicting active IDs still block recovery.
  [Manual restores and
  database rollbacks](../../deploy/local/README.md) require the same deletion.
  Normal restarts and code-only rollbacks preserve sessions. A failed local
  upgrade permits session row changes only after candidate services start.
  Schema and product data checks still apply.
- During rollout, `X-Trading-Max-Session` with value `web` or `ios` selects
  mandatory checks, including reads. It grants no access by itself.
  Unmarked Hub clients keep their old policy until the operator sets
  `TRADING_MAX_REQUIRE_DEVICE_SESSIONS=true` after phone acceptance.
  Settings validation receipts use a separate process-local key and expire
  on Hub restart.

## Consequences

Both switches default off. Production mode does not imply enrollment.
Existing pages and credential-free web probes keep using the server's
legacy proxy credential. Enable `TRADING_MAX_WEB_SESSIONS=1` on an isolated
preview to test registration. In this mode, launchers withhold both
bootstrap tokens and a missing or revoked cookie never falls back to the
proxy credential. The Hub keeps its token
for legacy clients, Connected AI and rollback compatibility. The host
wrapper owns the web heartbeat in the same OS process. This does not
isolate Node from the service account's filesystem.

[Deployment checks](../../deploy/macos/production-smoke.sh) stay GET-only
under ADR-0034. A five-minute HMAC proof derived locally from the Hub token
allows only dashboard, research status, latest snapshot and the exact
overview summary query on v1 and v2. Local upgrades pass the proof to
loopback snapshot and overview checks without registering a device.
It cannot list sessions or write. Strict local
setup uses a temporary session and revokes it on exit. Health, readiness
and admin keep their own policies.

Before switching the installed web service, verify Safari 16.4+, the phone PWA
and a second browser for equal access, writes, stream cancellation, cache
retention and independent revocation within 30 seconds online. Verify
Tailscale removal separately. Every scheduled or upgrade overview probe
must supply the short-lived proof before switching. Old pages without a
cookie must reopen. Enable Hub-wide enforcement only after browser,
deployment and end-to-end acceptance. Roll back Hub enforcement before
restoring the legacy web mode.

[Synthetic acceptance](../../hub/api/tests/test_device_sessions.py) covers
both clients, cross-site refusal, legacy cutover, expiry, missing and forged
tokens, immediate denial after revocation with a working second device,
busy storage, restart and recovery from a backup predating revocation.
The [offline browser test](../../apps/web/e2e/device-sessions.spec.ts)
uses a separate session-enabled web server in CI to check silent enrollment,
independent revocation and cache cleanup in two browser contexts.
The [Swift reader](../../apps/ios/HubReader.swift) takes an existing device
session and an injected transport. Its [contract check](../../apps/ios/tests/ReadContract.swift)
uses synthetic Hub bodies and verifies both request headers and a single
snapshot ID across the two summaries.

The [native entry point](../../apps/web/app/api/ios/[...path]/route.ts)
uses the existing private HTTPS web origin. It requires a recognised
non-loopback tailnet host, complete host discovery and the iOS marker.
It refuses browser origins, fetch metadata and cookies. The marker
distinguishes native traffic but is not authentication. Admission still
depends on the private network. Only fixed iPhone enrollment and five
GETs reach the configured loopback Hub. Reads use the presented bearer,
never the web service token. The browser session switch is independent.
Neither hop follows redirects. The phone UI is read-only, while the
device credential has the standard rights described above.
