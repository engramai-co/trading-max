# ADR-0128: MaxAI deferred manuals and fixed request prefix

## Status

Accepted

## Context

The local clock and the active page change between turns. Including them in the
opening instructions changes the prefix available to model prompt caches.
Pydantic AI delivers deferred instructions through history records that MaxAI's
verified streaming commit path previously omitted.

## Decision

- Use Pydantic AI's instruction-only deferred capabilities in the development
  `intent` profile. Bundle the three manuals in a fixed catalog order.
- Append the Hub-validated clock and page selection as request-scoped context.
  Keep shared instructions and intent tool-use rules in the fixed prefix.
  Include authorization restrictions in the request-scoped context when present.
- Ask for missing selections before any tool call. Load manuals for multi-step
  analyses after resolving the subject. Use direct reads for single lookups.
- Identify evaluation turns by the SDK run ID. Exclude the SDK's request-scoped
  tail from the user prompt trace.
- Save capability loads and instruction deltas beside the verified answer in
  SQLite. Replay loaded manuals after reload or context folding and include
  their model-visible text in the request budget.
- Omit saved manuals and their load records from outbound history in other
  profiles. Keep the stored records available when returning to `intent`.
