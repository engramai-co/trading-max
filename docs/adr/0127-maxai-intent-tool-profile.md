# ADR-0127: MaxAI intent tool profile

## Status

Accepted

## Decision

- Use the development-only `intent` profile for comparisons. It exposes the same
  ten read-only tools on every page. A conversation opened from a reading card
  also gets `read_selected_card`, with the selected object bound by the Hub.
- Dispatch each view to the existing operation and apply that operation's
  timeout. The receipt carries the model-facing tool and view alongside its
  `evidence_kind`. Facts and citation links use the operation name specified in
  [ADR-0126](0126-maxai-fact-evidence-kinds.md).
- Apply validated page defaults after selecting the operation. A page change
  can change defaults without changing the ten tool definitions.

## Consequences

The Hub and Suite A default to `tuned`. Suite A accepts
`--tool-profile intent` to select the candidate tool surface. The Suite A
rubric still uses its existing operation names.
