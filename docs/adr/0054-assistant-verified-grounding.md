# ADR-0054: MaxAI Closed-Vocabulary Grounding and Tool-Argument Redaction

## Status

Accepted

## Context

Parsing free-form prose risks presenting hallucinated balances as verified figures, and raw tool payloads expose internal query arguments in status steps.

## Decision

- Allow verified numbers strictly through a closed-vocabulary, pointer-only allowlist via `renderToolField` ([figures.ts](../../apps/web/workspace/assistant/figures.ts), [page-figures.ts](../../apps/web/workspace/assistant/page-figures.ts), [chat-reply.ts](../../apps/web/workspace/assistant/chat-reply.ts), [research-figures.ts](../../apps/web/workspace/assistant/research-figures.ts)).
- Verify chat prose sentence by sentence against the Hub's turn-local fact slots. The Hub writes each verified block before streaming it. Before any block is saved, the text output validator can request one repair under the same deadline and budget. The new attempt keeps the turn's tool results and slots. SQLite and outgoing history exclude the rejected draft, and later turns omit the repair prompt.
- Append one localized notice for unresolved tool or sentence gaps. Use controlled labels where the tool or field is known. A later verified result for the same metric clears its gap.
- Emit one explicit `data-turn-outcome` event per chat turn while the connection can still write. Normal turns report `answered`, `partial`, or `unable`. Cancellation, disconnect, timeout, and truncation report `interrupted`. Provider and Hub errors report `failed`. The outcome follows the last block and precedes the SDK terminal frame. Store it with the committed blocks and replay it through GET. Interruption or failure before any block is saved only when the conversation already exists. The next model request omits that attempt.
- Preserve backend benchmark endpoint-price invariants, distinguish `undefined` (unknown pointer) from `null` (absent value) in `researchFigure`, and keep `company_profile` excerpts verbatim in English.
- Redact internal tool arguments before rendering status steps ([work-steps.ts](../../apps/web/workspace/assistant/work-steps.ts)).
- Record `research-figures.fixture.json` from `test_research_readings` ([test_research_listing.py](../../hub/api/tests/test_research_listing.py), [research-figures.test.ts](../../apps/web/workspace/assistant/research-figures.test.ts)).

## Consequences

- Backend `test_research_readings` shape changes require regenerating `research-figures.fixture.json` in the same PR.
