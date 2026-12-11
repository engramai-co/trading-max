# ADR-0127: MaxAI intent tool profile

## Status

[Superseded by ADR-0130](0130-maxai-intent-tool-surface.md)

## Decision

- Use the development-only `intent` profile for comparisons. It exposes the same
  ten read-only tools on every page. A conversation opened from a reading card
  also gets `read_selected_card`. Every call in that conversation uses the
  card's existing operation allowlist and object bindings.
- Dispatch each view to the existing operation and apply that operation's
  timeout. The receipt carries the model-facing tool and view alongside its
  `evidence_kind`. Facts and citation links use the operation name specified in
  [ADR-0126](0126-maxai-fact-evidence-kinds.md).
- Apply validated page defaults after selecting the operation. A page change
  can change defaults without changing the ten tool definitions.

- Treat a latest-earnings call with `limit=1` as the same single-report read.
  Pagination applies to earnings history. Keep research dataset freshness on the
  research domain when correcting job-only fields.

## Consequences

The Hub and Suite A default to `tuned`. Suite A accepts
`--tool-profile intent` to select the candidate tool surface. Recorded
preparation turns replay under `tuned` and the Suite A rubric uses the
existing operation names.
