# ADR-0058: Command Palette Search Scope and Width Folding

## Status

Accepted

## Context

The command palette searches securities and navigation routes locally across English and Chinese keyboards (including full-width ASCII characters). Indexing ETF aliases or index lenses creates noisy duplicate hits, naive normalization shifts character offsets used for match highlighting, and persisting arbitrary visited URLs risks open-redirect or stale entries.

## Decision

- Exclude ETF aliases and index lenses from command search while keeping bare lenses safe, maintain an allowlisted ephemeral recent-visit history, and hand off `/research?find=` queries in place ([command-search.ts](../../apps/web/workspace/command-search.ts), [command-search.test.ts](../../apps/web/workspace/command-search.test.ts), [command-palette.tsx](../../apps/web/workspace/command-palette.tsx)).
- Normalize full-width ASCII via 1:1 `foldWidth` so string length and match-highlight indices remain exact.
- Enforce tri-state selection inside the palette so clearing or filtering does not silently execute an unintended default target.

## Consequences

- Match highlighting remains aligned on CJK full-width input without an extra index-mapping table.
- New routes or lenses must be explicitly added to the allowlist before appearing in recent visits.
