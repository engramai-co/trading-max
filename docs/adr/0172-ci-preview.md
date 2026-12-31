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

Require both PR shards of each project to pass `@critical` on the first
attempt. One retry is diagnostic only. A flaky result fails the job.
Split the full Linux run into three desktop and four mobile shards. Keep
the serial group on shard 2 of each project. Main and default manual runs are
observational. Pair a browser-only manual run with the Mac layout groups
on the same commit for pre-release coverage. Both fail a flaky test.
`layouts_only` selects `@mac-mobile` and `@mac-desktop`. Scheduled and
repeat runs retain the full nightly matrix.

Use a single worker for the 141-, 260- and 5,100-company batch renders, the
240-holding first-paint checks and the feedback timings. With four workers
on the shared runner the browser can still be parsing the row sizing probe
at the first paint, or miss the deadline for adding rows across frames.
Keep the original height and time limits. WebKit tool feedback p95 ranged
from 79 to 91 ms in isolated samples and 336 to 431 ms under contention.
Record all four timings on Linux WebKit. Enforce the 100 ms limit on macOS
WebKit and Chromium.

Use the nightly Mac for project-specific geometry confirmed by paired
screenshots. The font stack resolves differently on Ubuntu. This changes
line breaks in the Money and Review controls, narrow balances and valuation
readouts, sector label tiers, settings panel heights and the rasterized
scenario endpoints. Tag only affected combinations. Nightly runs all mobile
tests plus those desktop layouts under a loopback-only sandbox. A shared
timeout can cancel the run before the desktop checks even start. Give the
desktop layouts, serial mobile checks and three remaining mobile shards
independent runners and time limits. Keep sibling jobs running on failure.
Run one worker per Mac shard. With two workers on the same Mac, unrelated
WebKit navigations and context teardown repeatedly stalled together for
minutes, exhausting a shard's budget. Keep parallelism across runners.
