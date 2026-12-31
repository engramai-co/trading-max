# ADR-0053: MaxAI Turn Context, Tap Guards, and Non-TLS Conversation IDs

## Status

Accepted

## Context

Loopback HTTP workspaces run outside TLS secure contexts where `crypto.randomUUID()` is unavailable, and tapping the shared Stop/Send control as a stream finishes risks sending a draft unintentionally.

## Decision

- Keep retained page selections in turn context across reloads, isolate unsent from sent handoffs, separate opening-card from composer targets, and downgrade expired-publication retries via `withoutPublication` ([context.tsx](../../apps/web/workspace/assistant/context.tsx), [sidebar.tsx](../../apps/web/workspace/assistant/sidebar.tsx)).
- Preserve the input method of each handoff while the mobile sheet reopens. If the sheet is still hidden at first layout, retry the same focus target when it becomes visible. A tap focuses Close and keyboard activation focuses the composer ([shell.tsx](../../apps/web/workspace/assistant/shell.tsx)).
- When the exposure drawer finishes closing, preserve focus if the user has already moved into the docked assistant. Otherwise return focus to the originating company or its fallback ([look-through.tsx](../../apps/web/workspace/look-through.tsx)).
- Dismiss mobile sheets when following citations, guard popover focus restoration (`restoring.current`) against immediate reopening, and keep WebKit CJK orphan-prevention wrapping on sidebar prose ([cards.tsx](../../apps/web/workspace/assistant/cards.tsx), [citation.tsx](../../apps/web/workspace/assistant/citation.tsx), [shell.tsx](../../apps/web/workspace/assistant/shell.tsx)).
- When a citation finishes closing after Escape, preserve focus if the user has already moved to another control.
- Remember a pointer press on Stop until cancellation or click. Prevent that click's default action even if the stream finished and the button now says Send. A fresh press or keyboard submission can still send the draft.
- Generate conversation IDs with `crypto.getRandomValues` instead of `crypto.randomUUID` for plain HTTP loopback workspaces ([sidebar.tsx](../../apps/web/workspace/assistant/sidebar.tsx#L94-L96)).

## Consequences

- Retries after publication expiry trade strict snapshot pinning for request completion.
