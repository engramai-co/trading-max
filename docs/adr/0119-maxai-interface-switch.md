# ADR-0119: MaxAI interface switch, hidden by default

## Status

Accepted

## Context

The owner judged MaxAI not yet usable and chose to hide it while the backend is rebuilt and a designer reworks the interface. The existing "MaxAI disabled" state only replaced the sidebar with a prompt to enable it in Settings. The top bar entry, Ctrl/Cmd+J, the page reading cards and the background brief writer all stayed active for consented users.

## Decision

- Store one Hub preference, `assistant_preferences.visible` ([`0032_assistant_visibility.sql`](../../hub/backend/migrations/0032_assistant_visibility.sql), `DEFAULT 0`). New and upgraded installations therefore start hidden. `PUT /v1/settings/assistant` writes `visible` with the same write auth, `expectedRevision`, revision bump and settings audit as the other MaxAI preferences. The switch is independent of consent, models and `enabled`.
- The web client reads `assistantVisible` from `GET /v1/profile`, which every page already loads next to `assistantEnabled`. `GET /v1/settings/assistant` also returns `visible`. There is no build-time flag.
- `AssistantProvider` exposes `visible` ([context.tsx](../../apps/web/workspace/assistant/context.tsx)). While MaxAI is hidden, the provider closes the sidebar, skips `/assistant/status` and reports `ready`, `chatReady` and `consented` as false. The shell mounts neither `AssistantEntry` nor `AssistantPanel`, so no Ctrl/Cmd+J listener exists. Page readings, the valuation draft and their placeholders already require readiness or consent, so they render nothing and leave no reserved space.
- The hidden scope covers the top bar button, Ctrl/Cmd+J, the sidebar and phone full-screen conversation, the Overview daily and weekly brief, and the Performance attribution reading. It also covers Markets sector and global map readings, the look-through exposure reading and the [“Why” diagnosis](../../apps/web/workspace/settings-updates.tsx) for failed or interrupted updates in **Settings → Accounts & data → Update history**. The [diagnosis role](../../hub/api/trading_max_api/agent/diagnosis_role.py) keeps the `health` page identifier for compatibility with [ADR-0146](0146-decouple-operational-status-from-product-ui.md). On Research it hides the Chinese summary, earnings brief, your-position reading and key moments. Review habits and decision readings are hidden, as are the valuation "✦ Draft" action and the follow-up questions, "Continue in sidebar" and citations inside those cards. Settings → MaxAI stays, with the switch, model tiers, consent, privacy toggles and conversation deletion.
- The background brief writer and `resolve_assistant_connection(background=True)`, including its per-request dispatch check, require `visible`. Hiding MaxAI cancels in-flight background runs, and scheduled briefs bind no model. `review_habits_consented` on the Review lens also requires `visible`. Chat, reading and draft endpoints stay available so that turning the switch on restores MaxAI immediately.

## Consequences

- After the upgrade, existing users see no MaxAI until they turn on **Show MaxAI in the interface** in Settings → MaxAI. Their consent, models and conversations are preserved.
- Worker data fetches that only feed MaxAI readings still follow `assistant_enabled` while MaxAI is hidden. These are index news for listed indices and sector ETF histories, and they make no model calls.
- End-to-end specs that exercise MaxAI set `assistantVisible: true` in their profile fixtures. [`assistant-visibility.spec.ts`](../../apps/web/e2e/assistant-visibility.spec.ts) covers the hidden default and the switch.
