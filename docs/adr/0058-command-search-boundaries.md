# ADR-0058: Command Palette Search Scope and Width Folding

## Status

Accepted

## Context

The command palette searches securities and navigation routes locally across English and Chinese keyboards (including full-width ASCII characters). Indexing ETF aliases or index lenses creates noisy duplicate hits, naive normalization shifts character offsets used for match highlighting, and persisting arbitrary visited URLs risks open-redirect or stale entries.

## Decision

- Keep the `ETF` alias on the [dedicated look-through command](../../apps/web/workspace/command-search.test.ts). Match securities by ticker and name. [Lens queries](../../apps/web/workspace/command-search.ts) exclude indices and require an explicit security or a current ticker.
- Keep an allowlisted ephemeral recent-visit history. [Hand off](../../apps/web/workspace/shell.tsx) `/research?find=` queries in place on research pages without an `evidence` parameter.
- Normalize full-width ASCII via 1:1 `foldWidth` so string length and match-highlight indices remain exact.
- Enforce tri-state selection inside the palette so clearing or filtering does not silently execute an unintended default target.

## Consequences

- Match highlighting remains aligned on CJK full-width input without an extra index-mapping table.
- New routes or lenses must be explicitly added to the allowlist before appearing in recent visits.
