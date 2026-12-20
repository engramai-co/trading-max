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
