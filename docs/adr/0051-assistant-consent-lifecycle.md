# ADR-0051: MaxAI Consent Revision Pinning and Draft Suspension

## Status

Accepted

## Context

MaxAI disclosures govern whether user data may be sent to configured model routes. Probing assistant endpoints before consent is confirmed leaks user intent across windows, while discarding unsaved local drafts during transient status rechecks destroys user input.

## Decision

- Pin `DISCLOSURE_REVISION` in client code so disclosure wording updates force explicit re-acknowledgement ([assistant-settings.ts](../../apps/web/workspace/assistant-settings.ts)).
- Preserve retired saved curated model routes instead of silently clearing them when the catalogue changes.
- Subscribe `AssistantProvider` passively to the shared `assistantSettingsKey` cache, hide local drafts under `suspended` until consent loss is confirmed, and bypass the profile cache with bounded retry when a cross-window revision update arrives ([context.tsx](../../apps/web/workspace/assistant/context.tsx)).
- Apply three-state hysteresis to thread visibility so status checks do not flicker open threads ([shell.tsx](../../apps/web/workspace/assistant/shell.tsx)).

## Consequences

- Updating disclosure text requires bumping `DISCLOSURE_REVISION` to re-prompt existing browsers.
- The temporary `legacyConsent` fallback probing `/assistant/status` for older Hub servers that omit boolean `assistantEnabled` on `/profile` is tracked in the CMT-1E Excuse checklist (`cmt1-e-excuses.md`).
