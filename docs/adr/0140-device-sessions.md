# ADR-0140: Shared browser and iOS device sessions

## Status

Accepted. SEC-5 provides the Hub contract. SEC-6 and IOS-1 adopt it separately.

## Context

[Hub configuration](../../hub/api/trading_max_api/config.py) requires
`TRADING_MAX_API_TOKEN` in production. [Write authorization](../../hub/api/trading_max_api/routes/dependencies.py)
checks that bearer when configured. [Next.js](../../apps/web/lib/backend.ts)
injects `PORTFOLIO_BACKEND_TOKEN` on every backend fetch. Revoking it affects everyone.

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
  On 401, silently re-enroll once and retry only reads. Never replay writes.
- `GET /v1/device-sessions` lists active metadata and identifies this session.
  `DELETE /v1/device-sessions/{session_id}` commits revocation before 204.
  The next protected request fails. In-flight work may finish. A lost
  device can enroll again while admitted. Revoke its session and remove
  the device from Tailscale.
- While stopped, verify the restored database, then clear all sessions
  in one transaction before reopening. [Local restore](../../deploy/local/upgrade.sh)
  records this step in the existing swap intent so retry can repeat the
  deletion after the database fingerprint changes. [Manual restores and
  database rollbacks](../../deploy/local/README.md) require the same deletion.
  Normal restarts and code-only rollbacks preserve sessions.

## Consequences

Session listing and revocation always require a session. Product enforcement
defaults off. SEC-6 will use a per-browser HttpOnly SameSite=Strict host-only
cookie (Secure over HTTPS, HTTP only on loopback), forward each request's
token including server renders and streams, remove shared secrets from Next,
rotate the old bearer and enable session checks on product reads and writes.
Health, readiness and admin keep their own policies. IOS-1 will use device-only
Keychain and the private HTTPS entry point.

[Synthetic acceptance](../../hub/api/tests/test_device_sessions.py) covers
both clients, cross-site refusal, legacy cutover, expiry, missing and forged
tokens, immediate denial after revocation with a working second device,
busy storage, restart and recovery from a backup predating revocation.
