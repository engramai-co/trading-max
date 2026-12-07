# ADR-0054: MaxAI Closed-Vocabulary Grounding and Tool-Argument Redaction

## Status

Accepted

## Context

Parsing free-form prose risks presenting hallucinated balances as verified figures, and raw tool payloads expose internal query arguments in status steps.

## Decision

- Allow verified numbers strictly through a closed-vocabulary, pointer-only allowlist via `renderToolField` ([figures.ts](../../apps/web/workspace/assistant/figures.ts), [page-figures.ts](../../apps/web/workspace/assistant/page-figures.ts), [chat-reply.ts](../../apps/web/workspace/assistant/chat-reply.ts), [research-figures.ts](../../apps/web/workspace/assistant/research-figures.ts)).
- Verify streamed prose atomically per span; keep evidence-only cards on interrupted streams.
- Preserve backend benchmark endpoint-price invariants, distinguish `undefined` (unknown pointer) from `null` (absent value) in `researchFigure`, and keep `company_profile` excerpts verbatim in English.
- Redact internal tool arguments before rendering status steps ([work-steps.ts](../../apps/web/workspace/assistant/work-steps.ts)).
- Record `research-figures.fixture.json` from `test_research_readings` ([test_research_listing.py](../../services/api/tests/test_research_listing.py), [research-figures.test.ts](../../apps/web/workspace/assistant/research-figures.test.ts)).

## Consequences

- Backend `test_research_readings` shape changes require regenerating `research-figures.fixture.json` in the same PR.
