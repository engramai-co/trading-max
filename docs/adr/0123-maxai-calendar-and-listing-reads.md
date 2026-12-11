# ADR-0123: MaxAI calendar and listing reads

## Status

Accepted

## Context

Saved MaxAI conversations contained tool timeouts at the eight-second cutoff. A synthetic
benchmark through the chat dispatcher showed that multi-security event reads rebuilt the
same published listing sources for every ticker. Economic release rows depend on their own
published table and can be read without that listing work.

## Decision

- Use the existing snapshot-bound turn cache for the lightweight listing sources. Keep
  incomplete venue metadata indexed by symbol and apply the full-read fallback to each
  requested listing and its existing candidate aliases.
- When the requested calendar category is macro only, use the same macro table, market
  zone, row identity and paging as the combined calendar. Report source coverage for the
  requested category.

## Consequences

Fresh turns rebuild the lightweight listing index. The synthetic benchmark identifies
where those reads spend time and measures worker completion separately from the caller's
deadline. The timing does not attribute any individual production timeout.
