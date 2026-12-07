# ADR-0077: Research Notebook Save Invalidation and Session Draft Storage

## Status

Accepted

## Context

Overlapping saves to different notes can overwrite newer state if patched with `setQueryData`, native `<input type="date">` reports partial typing as `""`, and restricted browsers can reject `sessionStorage` writes.

## Decision

- Invalidate `journalKey` after each save instead of calling `setQueryData` ([research-notebook.tsx](../../apps/web/workspace/research-notebook.tsx#L133-L139)).
- Gate `<input type="date">` draft updates on `validity.valid` so incomplete edits do not erase the saved review date.
- Store dirty drafts in `sessionStorage` per normalized ticker and note ID, preserving `baseRevision` across dismissal ([research-note-draft.ts](../../apps/web/workspace/research-note-draft.ts), [research-note-draft.test.ts](../../apps/web/workspace/research-note-draft.test.ts)).
- When `sessionStorage` is unavailable or `setItem` throws, `writeStored` intentionally degrades to the in-memory `memoryDrafts` `Map` ([research-note-draft.ts](../../apps/web/workspace/research-note-draft.ts#L81-L95)). That guarantee is limited strictly to the **current page session** (lost on full reload or tab close).

## Consequences

- Unsaved edits survive editor dismiss/reopen within the current page session even when `sessionStorage` refuses writes.
- Known defect: `removeStored` ([research-note-draft.ts](../../apps/web/workspace/research-note-draft.ts#L97-L106)) drops `memoryDrafts` and swallows `removeItem` failures without a deletion tombstone, letting a persisted draft reappear on reopen; tracked in `cmt1-e-excuses.md`.
