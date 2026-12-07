# ADR-0082: Company Profile Sentence Splitting and FNV-1a Citation Parity

## Status

Accepted

## Context

MaxAI cites individual sentences from company profiles by stable hash IDs emitted by the Hub's `company_profile` tool. Any divergence in whitespace normalization, abbreviation handling, or UTF-8 hashing silently breaks inline citation highlighting and reopening in the web client.

## Decision

- Keep `profileSentences` (whitespace collapsing, boundary regex, and abbreviation exclusions) and `sentenceId` (32-bit UTF-8 FNV-1a lowercase 8-character hex digest) bit-for-bit identical to the API's `company_profile` tool ([company-profile.ts](../../apps/web/workspace/company-profile.ts#L1-L22)).

## Consequences

- Client sentence splitting or hash changes cannot be refactored independently; any update must land alongside the Hub `company_profile` implementation and account for existing persisted citations.
