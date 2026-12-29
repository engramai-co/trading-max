# ADR-0051: MaxAI Consent Revision Pinning and Draft Suspension

## Status

Accepted

## Context

MaxAI disclosures govern whether user data may be sent to configured model routes. Probing assistant endpoints before consent is confirmed leaks user intent across windows, while discarding unsaved local drafts during transient status rechecks destroys user input.

## Decision

- Pin `DISCLOSURE_REVISION` in client code so disclosure wording updates force explicit re-acknowledgement ([assistant-settings.ts](../../apps/web/workspace/assistant-settings.ts)).
- Authorize each additional chat provider separately at its tested destination. A matching URL alone grants no access. An explicit chat route can switch providers on any turn. The quick, complex and background tiers stay on the default provider.
- Bind [additional consents](../../hub/backend/migrations/0037_assistant_chat_consents.sql) to the integration and preference revisions. Only writes that understand the grants carry them forward. A rolled-back build that changes preferences invalidates them, and deleting an integration cascades to its grant even if a new connection reuses the same ID and revision. Check the binding again before dispatch.
- Advance the preference revision when an existing connection is deleted, changes destination or replaces credentials, even when consent is pending. On startup, do the same for a deletion recorded by an older build after the last preference update. Older builds retain the default consent on deletion, so check the last recorded deletion against its acceptance time before trusting that consent.
- Preserve retired saved curated model routes instead of silently clearing them when the catalogue changes.
- Subscribe `AssistantProvider` passively to the shared `assistantSettingsKey` cache, hide local drafts under `suspended` until consent loss is confirmed, and bypass the profile cache with bounded retry when a cross-window revision update arrives ([context.tsx](../../apps/web/workspace/assistant/context.tsx)).
- Apply three-state hysteresis to thread visibility so status checks do not flicker open threads ([shell.tsx](../../apps/web/workspace/assistant/shell.tsx)).

## Consequences

- Updating disclosure text requires bumping `DISCLOSURE_REVISION` to re-prompt existing browsers.
- Status requests require an enabled, visible profile and confirmation of any cross-window consent change.
- Withdrawing the main consent, removing its connection or changing its destination disables MaxAI and clears additional grants. Removing an additional grant leaves the default provider available. Visibility is independent.
