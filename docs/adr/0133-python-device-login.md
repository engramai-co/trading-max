# ADR-0133: Use Pydantic AI for ChatGPT device login

## Status

Accepted

## Context

Pydantic AI 2.80 includes the device flow missing when ADR-0009 was written.
Only first sign-in still required a Node helper.

## Decision

[OAuth sessions](../../hub/api/trading_max_api/oauth.py) use the SDK flow with a
15-minute deadline, the fixed verification page and redirects disabled. Keep
the same keychain entries, refresh locking and account routing. This supersedes
only the device-login part of ADR-0009.

## Consequences

Existing sessions need no conversion. Local upgrades preserve the helper only
for older releases that shipped it. Use the target's upgrade script when
crossing the boundary from a release that unconditionally installs the helper.
