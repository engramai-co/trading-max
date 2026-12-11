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
  Keep shared instructions in the fixed prefix.
- Identify evaluation turns in the `intent` profile by the original UI message ID
  and exclude the SDK's request-scoped tail from the user prompt trace.
- Save capability loads and instruction deltas beside the verified answer in
  SQLite. Replay loaded manuals after reload or context folding and include
  their model-visible text in the request budget.
- Omit saved manuals and their load records from outbound history in other
  profiles. Keep the stored records available when returning to `intent`.
