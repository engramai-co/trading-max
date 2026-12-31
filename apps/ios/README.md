# iPhone snapshot reader contract

[HubModels.swift](HubModels.swift) contains Swift projections of the
[Hub OpenAPI contract](../../contracts/openapi.json). The native app and
its private HTTPS entry point are separate deployment work. The paths below
are Hub paths. Keep the Hub on loopback and use an isolated synthetic Hub
for development. The browser proxy handles browser cookies.

## Device session

On first open, silently `POST /v1/device-sessions` with JSON
`{"client":"ios","label":"iPhone"}`. Decode the 201 as `IssuedSession`.
Keep the token in device-only Keychain storage for this Hub. Send
`Authorization: Bearer <token>` and `X-Trading-Max-Session: ios` on every
subsequent request. During rollout the second header requests mandatory
session checks even when legacy clients can read without a token.
[ADR-0140](../../docs/adr/0140-device-sessions.md) grants every device the
same rights. This reader only requests portfolio data and manages sessions.

`GET /v1/device-sessions` returns `ActiveSessions` with `currentId`. Check on
resume and at least every 30 seconds while active and online to detect
revocation within 60 seconds. A second device
can `DELETE /v1/device-sessions/{id}`. After 204 the next protected request
returns 401, including conditional reads. On 401 hide the portfolio, clear the
session and its local copies, and stop polling. Do not re-enroll in the same
session. A lost device also needs removal from Tailscale.

## One snapshot per refresh

1. `GET /v1/snapshots/latest` and read `SnapshotManifest.runId` once.
2. Request both summaries with that ID, even if another snapshot appears.
   Check the returned `runId` and `view` before displaying the pair.

| GET | Fields in `DashboardLensV2` |
| --- | --- |
| `/v2/dashboard/lens/overview?detail=summary&run_id={id}` | `citedAccount` carries Invest and ISA totals in GBP by default. |
| `/v2/dashboard/lens/holdings-positions?detail=summary&run_id={id}` | `holdings` can be omitted for an empty portfolio. A missing `allocationPct` means the weight is unavailable. |

Keep each ETag with its decoded body, keyed by Hub, session ID, path and query.
Send that tag unchanged in `If-None-Match`. A 304 has no body. Reuse only the
matching entry. A 200 replaces it. On 404 discard the pair and resolve the
latest ID again. A 503 can mean no publication yet or unavailable storage.
Keep the session and retry later. Existing v1 readers retain their response
shape and allocation requirements.

## Swift reader

[HubReader.swift](HubReader.swift) enrolls and validates a device at a
private HTTPS Hub using an injected transport. Pass the last complete pair
for conditional reads. The reader checks both views and IDs, retries a
missing snapshot once and leaves session storage to the caller. The
synthetic check uses in-memory Hub responses without contacting a server.

The [component workflow](../../.github/workflows/component-packages.yml)
checks `ios-vX.Y.Z` against [Reader.xcconfig](Reader.xcconfig). It tests
the reader on macOS and type-checks it with the iOS simulator SDK. It
produces Swift source and color assets. Simulator execution, a signed app
target and distribution still require separate work.

## Verify

Run `uv run --frozen python tools/generate_ios_types.py` to regenerate.
The [API tests](../../hub/api/tests/test_ios_read_contract.py) check for
drift in CI and exercise both rollout modes against an in-memory HTTP client.
Run `uv run --frozen pytest hub/api/tests/test_ios_read_contract.py` on macOS
with Xcode installed to compile and exercise the Swift reader.
