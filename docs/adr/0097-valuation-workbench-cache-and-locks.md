# ADR-0097: Valuation Workbench Spot-Decoupled Caching and MaxAI Locks

## Status

Accepted

## Context

Coupling valuation form identity or `dataVersion` to live spot prices resets unsaved edits or triggers spurious HTTP 409 conflicts on every quote tick, while reverting `workbenchState` on refresh errors hides active edits.

## Decision

- Exclude spot price from `editorIdentity`; include it in `valuationPreviewQuery`'s key while keeping `dataVersion` anchored to the research snapshot ([research-valuation-workbench.tsx](../../apps/web/workspace/research-valuation-workbench.tsx), [valuation-queries.ts](../../apps/web/workspace/valuation-queries.ts), [valuation-queries.test.ts](../../apps/web/workspace/valuation-queries.test.ts)).
- Key `valuationDefaultsQuery` on `[source, price, asOf]`, mirror successes to `loadedValuationQuery`, scope `placeholderData` to `queryKey[1..4]`, retry dropped non-`ApiError` requests once, and seed explicit-family caches (`familySelection: "override"`, original `updatedAt`) when confirming auto-selected families.
- Keep `workbenchState` monotonic once in `editor`: later refresh errors never revert to `error`/`pending`.
- Enforce `lockedInputs` server-side; unstage AI proposals in place on consent withdrawal without unmounting manual edits ([valuation-draft-editor.tsx](../../apps/web/workspace/valuation-draft-editor.tsx)).

## Consequences

- Positional `placeholderData` slices depend on `valuation-queries.ts` key order (verified in `valuation-queries.test.ts`).
