# ADR-0172 · Generate isolated offline data for browser tests

Accepted.

Public pull requests must work without secrets, provider availability or
redistributing market data. Each shard builds a fresh `CI_SYNTHETIC_V1`
workspace outside the checkout. A versioned fixture supplies invented
positions, trades, prices, FX, statements, holdings and earnings dates.
Reuse the broker importer, worker stages, typed snapshot publication and
research lenses. Reject a failed build. Keep the provider-backed preview
separate and refuse to mix its state with synthetic data.

Only loopback can carry traffic. Chromium ignores loopback when determining
`navigator.onLine`. Give it a host-only /32 on a dummy link with no peer,
no IPv6 address and no route off the host. Check both routing tables before
the build. WebKit uses GLib, whose default network monitor expects a default
route. Use its base monitor for Playwright so tests can toggle the browser's
offline state without granting network access.

Use UTC for processes and browser contexts. Freeze the Python clock at
2026-11-11 12:00 UTC during generation.
Start the server at that instant and let time advance for worker leases and
polling. Set the Playwright clock for date-sensitive readings and allow tests
with their own timelines to advance them independently. Generated run IDs and
liveness timestamps stay unique. Assertions target deterministic business data.

PRs run `@critical` on both projects. Full Linux runs keep desktop in two
shards and split the slower mobile project into three. Run the 5,100-company
render and latency probes with a single worker. Four workers on the shared
Linux runner pushed WebKit tool feedback p95 from 74 to 360 ms. Even isolated
samples reached 108 ms. Record the four timings on Linux WebKit, enforce
100 ms on macOS WebKit and both desktop environments.

Use the nightly Mac for project-specific geometry confirmed by paired
screenshots. The font stack resolves differently on Ubuntu. This changes
line breaks in the Money and Review controls, narrow balances and valuation
readouts, sector label tiers, settings panel heights and the rasterized
scenario endpoints. Tag only affected combinations. Nightly runs all mobile
tests plus those desktop layouts under a loopback-only sandbox.
