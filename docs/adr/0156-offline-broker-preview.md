# ADR-0156 · Serve seeded broker previews offline

Accepted.

Public quote and index timeouts made Playwright results depend on network conditions.
Keep the online fixture build from [ADR-0032](0032-broker-preview-and-repo-tooling.md).
Run each suite against a fresh copy of that seed.

Only the preview server restricts Python DNS and connections to loopback. Use
asyncio so the API and worker share the socket guard. Stub the native curl
transport used by yfinance separately because it bypasses Python sockets.
Log one line per refusal without request details. Existing cached data and
unavailable responses remain visible.

Company logos are fetched by Next.js. Set `TRADING_MAX_BROKER_PREVIEW=1`
on each preview web server to return its existing 204 fallback locally.
Tests requiring a specific image provide their own fixture.
