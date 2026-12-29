# ADR-0095: Valuation Evidence Notice Settlement and Restatement Precision

## Status

Accepted

## Context

Filing comparisons are deterministic and must not depend on AI consent. Fixed rounding collapses small restatements into identical labels, and settling notices on placeholder data drops unread filing changes.

## Decision

- Keep evidence notices and `valuation-maintenance` comparisons strictly deterministic, decoupled from `useAssistant().consented`, and lazy-loaded ([evidence-notices.ts](../../apps/web/workspace/evidence-notices.ts), [evidence-notices.test.ts](../../apps/web/workspace/evidence-notices.test.ts), [settings-preferences.tsx](../../apps/web/workspace/settings-preferences.tsx)).
- Key comparisons on `publication` (`queryKey[3]`), clearing `placeholderData` across publications; scope notices to the newest `savedModel.id`; treat `?evidence=open` as one-shot via `replaceRoute`; reset when `predatesNotice`; and settle *only* after a completed comparison matching the notice ([valuation-queries.ts](../../apps/web/workspace/valuation-queries.ts), [research-valuation-workbench.tsx](../../apps/web/workspace/research-valuation-workbench.tsx)).
- Compare the [saved reporting period](../../hub/backend/src/trading_max/research/valuation_maintenance.py) in its reporting currency. In [`distinct()`](../../apps/web/workspace/valuation-maintenance.tsx), use one shared compact unit and increase both labels' precision together if different values round to the same text. Fall back to the original amounts if the labels still match ([English and Chinese examples](../../apps/web/workspace/valuation-maintenance.test.ts)).
- Distinguish trailing P/E `"Not meaningful"` from `"—"`, clamp unlevered equity downside at `-100%`, and sync scenario hover via `series[seriesIndex].id` excluding `hovered` from `option` deps ([research-valuation-readout.tsx](../../apps/web/workspace/research-valuation-readout.tsx), [valuation-scenario-comparison.tsx](../../apps/web/workspace/valuation-scenario-comparison.tsx)).

## Consequences

- Restatements remain reviewable without AI consent and never auto-dismiss on stale cache payloads.
