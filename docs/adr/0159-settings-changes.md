# ADR-0159 · Record sensitive Settings changes without values

## Status

Accepted

## Context

The owner needs to see changes that can outlive a device session (N4).
Credential material and settings values must stay private.

## Decision

[Settings](../../hub/api/trading_max_api/settings.py) compares existing
credential fingerprints and routes locally after successful writes. Broker
codes include market data keys. ChatGPT login has its own start, success
and logout codes. Changing the default at login also records a route change.
Tests of credentials, repeated identical writes and login status polls
produce no changes.

The local settings audit attributes changes to the authenticated device
session ID, including the session that started an OAuth login. Requests
without a device session retain `local`. Device labels and IP addresses
stay out of the audit. This actor is never sent to diagnostics.

Queue only a fixed code and UTC timestamp in memory. The next
[diagnostics round](../../hub/api/trading_max_api/diagnostics.py) commits
these as point events with a constant subject under the existing 90-day
retention policy. Retry on a failed round.

The authenticated read-only `/admin/v1/issues` feed shares one cursor and
page limit between `issues` and `settingsChanges`. Either list can be empty
on an intermediate page. Admin deduplicates changes by code and timestamp,
keeps 30 days, and excludes them from incidents and alerts. Missing data
from older Hubs means unknown. No actor, account or configuration value
is part of the event.

## Consequences

Settings requests never wait for diagnostics storage. A restart loses
uncommitted changes. A full queue (512 entries) drops new events with a
generic warning.

## Release and rollback

1. Release the reader (SEC-10a) and update admin. The Hub returns an empty
   `settingsChanges` list until it sees rows with subject `settings:change`.
   It can replay those rows from the beginning or from a cursor.
2. In a separate Hub release, enable the writer (SEC-10b). A one-release
   rollback now lands on the compatible reader. Keep it as the rollback target.

A Hub older than the reader rejects settings rows as invalid issues and
can mark diagnostics unavailable. Before rolling back past the reader, stop
the services and run the following against the Hub's `diagnostics.db`.
This deletes the retained settings events. Automatic rollback does not
perform this cleanup.

```sql
DELETE FROM diagnostic_issues WHERE rule_name = 'settings';
```
