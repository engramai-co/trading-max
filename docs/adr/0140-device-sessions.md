# ADR-0140: Shared browser and iOS device sessions

## Status

Proposed for SEC-5. Owner decisions below.

## Context

[Hub configuration](../../hub/api/trading_max_api/config.py) requires
`TRADING_MAX_API_TOKEN` in production. [Write authorization](../../hub/api/trading_max_api/routes/dependencies.py)
checks that bearer when configured and otherwise permits writes. It does
not cover every read. [Next.js](../../apps/web/lib/backend.ts) injects
`PORTFOLIO_BACKEND_TOKEN` on every backend fetch. Revoking it affects everyone.

Tailscale sharing controls remote admission. Keep the Hub on loopback,
[Hub guards](../../hub/api/trading_max_api/app.py), [proxy checks](../../apps/web/lib/backend-proxy.ts)
and separate admin authentication. All admitted devices can read, chat,
change settings and manage sessions. Keep ChatGPT login and provider
credentials independent. No user directory or roles.

## Decision

- On first use, send JSON `POST /v1/device-sessions` with `client` (web or
  ios) and a display label through the existing private entry point or
  local installation. Require no shared secret. Reject cross-site browser
  enrollment. Require a matching Origin on browser writes and keep Fetch
  Metadata checks. Native requests use the private HTTPS entry point.
- Return 201 with public session ID, expiry and a fresh opaque 256-bit
  token once. Add product SQLite table `device_sessions` per
  [ADR-0138](0138-migration-window.md) with random `id` primary key,
  `client`, `label`, unique `token_sha256`, `generation`, UTC `created_at`,
  `expires_at` and nullable `revoked_at`. Never log tokens or put them in URLs.
- Next consumes the token server-side and returns only metadata plus a
  host-only HttpOnly SameSite=Strict cookie, Path=/, Secure over HTTPS
  (allow HTTP only for local loopback). iOS uses device-only Keychain.
  Both forward `Authorization: Bearer <token>` to the Hub. Use private,
  no-store responses. Never share credentials or data caches across requests.
- Require a fresh committed lookup by digest and current generation for
  every product read and write, including stream opening. Missing, unknown,
  expired or revoked credentials return 401 with a Bearer challenge.
  Exempt enrollment and retain existing health, readiness and admin paths.
  `GET /v1/device-sessions` lists active metadata and identifies this session.
  `DELETE /v1/device-sessions/{id}` commits revocation before 204. The next
  request fails even on another connection. Already admitted work may finish.
- Keep a random generation outside the database and all backup sets.
  Preserve it across restarts and code-only rollbacks. With services stopped,
  rotate it durably **before** any backup restore or database rollback,
  including [local recovery](../../deploy/local/upgrade.sh) and manual swaps.
  Block startup on incomplete rotation. A lost generation requires a fresh
  one. Restored rows cannot authenticate. An out-of-band copy bypassing
  rotation can revive sessions and is unsupported.

## Consequences

Ship additive migration, OpenAPI and synthetic Hub tests first. After
acceptance, SEC-6 and IOS-1 can proceed in parallel. Stage session enforcement
until Next forwards the per-request cookie on all paths, including server
renders and streams. At cutover remove shared secrets from the web process,
rotate the old bearer, enforce sessions on all product paths and remove
anonymous and shared-token fallback there. Preserve Hub-internal secret uses.
SEC-6 must enforce passkey verification at issuance on the Hub, closing any
open bootstrap path that could bypass login.

**Owner decisions.** Recommend silent first enrollment, a fixed 90-day
lifetime and explicit sign-in after 401 with no automatic retry. Revocation
kills a session. A device still admitted by Tailscale can clear storage
and enroll again during open enrollment. For a lost device remove network
access too. If revocation alone must bar re-entry, require independent
approval for new enrollments. Confirm mandatory generation rotation in
every restore procedure, including managed operations.

**Synthetic acceptance.** Enroll both clients, exercise reads, settings,
chat and ChatGPT login. Reject cross-site enrollment and writes, absent,
forged, expired and legacy tokens after cutover. Verify cookie flags and
secret-free lists and logs. Revoke A, immediately deny its read, write and
stream reopen while B works. Restart normally, then restore a pre-revocation
backup and separately roll back SQLite. Deny both old tokens each time,
including A, and accept fresh enrollment. Check interrupted recovery,
health, readiness and admin isolation.
