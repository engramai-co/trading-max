# ADR-0097: Valuation Workbench Spot-Decoupled Caching and MaxAI Locks

## Status

Accepted

## Context

Coupling valuation form identity or `dataVersion` to live spot prices resets unsaved edits or triggers spurious HTTP 409 conflicts on every quote tick, while reverting `workbenchState` on refresh errors hides active edits.

## Decision

- Exclude spot price from `editorIdentity`; include it in `valuationPreviewQuery`'s key while keeping `dataVersion` anchored to the research snapshot ([research-valuation-workbench.tsx](../../apps/web/workspace/research-valuation-workbench.tsx), [valuation-queries.ts](../../apps/web/workspace/valuation-queries.ts), [valuation-queries.test.ts](../../apps/web/workspace/valuation-queries.test.ts)).
- Key `valuationDefaultsQuery` on `[source, price, asOf]`, mirror successes to `loadedValuationQuery`, scope `placeholderData` to `queryKey[1..4]`, retry dropped non-`ApiError` requests once, and seed explicit-family caches (`familySelection: "override"`, original `updatedAt`) when confirming auto-selected families.
- Keep the editor and its last preview through a [failed refresh and retry](../../apps/web/workspace/valuation-queries.test.ts#L138-L183) for the same research and family.
- Enforce [`lockedInputs` on the Hub](../../hub/api/tests/test_valuation_maintenance.py#L265-L321). When consent is withdrawn, the [workbench](../../apps/web/workspace/research-valuation-workbench.tsx#L630-L661) restores the fields of accepted proposals and [preserves manual edits](../../apps/web/e2e/valuation-refresh.spec.ts#L1993).

## Consequences

- Positional `placeholderData` slices depend on `valuation-queries.ts` key order (verified in `valuation-queries.test.ts`).
