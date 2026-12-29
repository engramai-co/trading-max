# ADR-0090: Settings Optimistic Concurrency and Reload Retention

## Status

Accepted

## Context

Multiple Settings panels share revisioned backend endpoints (`/settings/automation`, market-data writes). Overlapping submits overwrite concurrent edits, background refetches wipe HTTP 409 conflict drafts, and transient reload errors blank out active forms.

## Decision

- Guard market-data writes with a shared `writeKey` lock across tab switches, synchronous `writeInFlight` double-submit check, cache-confirmed lock release (without awaiting refetch), and `preventDismiss` during pending writes ([settings-market-data.tsx](../../apps/web/workspace/settings-market-data.tsx)).
- Automation updates accept the live, performance and research switches and the evidence notice preference. Retired nightly and intraday keys fail validation.
- Serialize saves across panels sharing `/settings/automation` revisions. Immediate switches revert to the last confirmed value on failure. Retry fetches the latest revision before reapplying the change.
- Keep personal preferences and model assignments at their attempted revision after HTTP 409. Preserve the draft through tab changes and refetches, and block resubmission until discard or reload. Model assignments include overrides and spending limits.
- Restore blank account labels to their defaults on submission and use the same values when reconciling the saved profile ([settings-drafts.ts](../../apps/web/workspace/settings-drafts.ts)).
- Write confirmed settings through to the cache, keep retired CFD historical import counts, and retain loaded panels behind one retry notice on reload failure ([settings-preferences.tsx](../../apps/web/workspace/settings-preferences.tsx), [settings-query.ts](../../apps/web/workspace/settings-query.ts), [settings.tsx](../../apps/web/workspace/settings.tsx), [retained-result.ts](../../apps/web/workspace/retained-result.ts)).
- Let shell locale changes supersede the in-memory Settings preview even while Settings is unmounted ([settings-draft-provider.tsx](../../apps/web/workspace/settings-draft-provider.tsx)).

## Consequences

- Conflicting `409` edits stay visible instead of silently resetting on background refetches.
- Model route saves return the committed revision or HTTP 409. Only a successful save reconciles edits made while the request was pending.
