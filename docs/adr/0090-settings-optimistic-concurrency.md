# ADR-0090: Settings Optimistic Concurrency and Reload Retention

## Status

Accepted

## Context

Multiple Settings panels share revisioned backend endpoints (`/settings/automation`, market-data writes). Overlapping submits overwrite concurrent edits, background refetches wipe HTTP 409 conflict drafts, and transient reload errors blank out active forms.

## Decision

- Guard market-data writes with a shared `writeKey` lock across tab switches, synchronous `writeInFlight` double-submit check, cache-confirmed lock release (without awaiting refetch), and `preventDismiss` during pending writes ([settings-market-data.tsx](../../apps/web/workspace/settings-market-data.tsx)).
- Automation updates accept the live, performance and research switches and the evidence notice preference. Retired nightly and intraday keys fail validation.
- Serialize saves across panels sharing `/settings/automation` revisions, pin rejected `409` drafts until explicit reload, write confirmed settings through to the cache, keep retired CFD historical import counts, and retain loaded panels behind one retry notice on reload failure ([settings-preferences.tsx](../../apps/web/workspace/settings-preferences.tsx), [settings-query.ts](../../apps/web/workspace/settings-query.ts), [settings.tsx](../../apps/web/workspace/settings.tsx), [retained-result.ts](../../apps/web/workspace/retained-result.ts)).
- Let shell locale changes supersede the in-memory Settings preview even while Settings is unmounted ([settings-draft-provider.tsx](../../apps/web/workspace/settings-draft-provider.tsx)).

## Consequences

- Conflicting `409` edits stay visible instead of silently resetting on background refetches.
- `reconcileModelRoutingDraft`'s silent drop on unexpected revisions (tolerating older Hub services without strict 409 CAS on `PUT /settings/llm/routes`) is tracked in `cmt1-e-excuses.md`.
