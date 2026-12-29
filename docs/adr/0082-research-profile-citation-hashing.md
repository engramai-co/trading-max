# ADR-0082: Company Profile Sentence Splitting and FNV-1a Citation Parity

## Status

Accepted

## Context

The Hub returns up to twelve English source sentences in `company_profile`. A citation identifies one sentence by its position and a fingerprint of its exact text.

## Decision

- Keep [web](../../apps/web/workspace/company-profile.ts) and [Hub](../../hub/api/trading_max_api/agent/research_tools.py) whitespace normalization, sentence boundaries and abbreviation exclusions aligned. Both test suites check the [same sentences and fingerprints](../../apps/web/workspace/company-profile.fixture.json), including U+0085 and mixed-language text. The tool still skips CJK descriptions for Chinese restatement.
- [Build the citation](../../apps/web/workspace/assistant/research-figures.ts) from the indexed tool sentence. Hash its UTF-8 bytes with 32-bit FNV-1a and use eight lowercase hexadecimal digits.

## Consequences

- [Reopening](../../apps/web/workspace/assistant/cited-research.tsx) checks the snapshot, evidence ID and fingerprint of the sentence at that index in the returned array. It does not split the description again. Changing the fingerprint or the Hub's sentence ordering can invalidate saved links.
