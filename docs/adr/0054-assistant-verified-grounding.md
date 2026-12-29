# ADR-0054: MaxAI Closed-Vocabulary Grounding and Tool-Argument Redaction

## Status

Accepted

## Context

Parsing free-form prose risks presenting hallucinated balances as verified figures, and raw tool payloads expose internal query arguments in status steps.

## Decision

- Allow verified numbers strictly through a closed-vocabulary, pointer-only allowlist via `renderToolField` ([figures.ts](../../apps/web/workspace/assistant/figures.ts), [page-figures.ts](../../apps/web/workspace/assistant/page-figures.ts), [chat-reply.ts](../../apps/web/workspace/assistant/chat-reply.ts), [research-figures.ts](../../apps/web/workspace/assistant/research-figures.ts)).
- Verify chat prose sentence by sentence against the Hub's turn-local fact slots. The Hub writes each verified block before streaming it. Before any block is saved, the text output validator can request one repair under the same deadline and budget. The new attempt keeps the turn's tool results and slots. The repair request preserves tool call and result pairs and removes the failed attempt’s draft text from all responses. SQLite excludes that draft, and later turns omit the repair prompt.
- Check explicit account names before and after each fact slot within its clause. Split between amounts at the first comparison or clause boundary so the comparison target belongs to the next amount. A conjunction can also separate amounts unless it lists the component accounts of a broker total. A mismatch uses the same sentence repair path.
- Append one localized notice for unresolved tool or sentence gaps. Use controlled labels where the tool or field is known. A later verified result clears an execution gap for the same tool and validated arguments, including page and schema defaults. For an argument-validation gap, the next successful call must match the same tool and the known arguments outside the fields that need correction.
- Emit one explicit `data-turn-outcome` event per chat turn while the connection can still write. Normal turns report `answered`, `partial`, or `unable`. Cancellation, disconnect, timeout, and truncation report `interrupted`. Provider and Hub errors report `failed`. The outcome follows the last block and precedes the SDK terminal frame. An in-flight terminal write settles before the stream releases the conversation. When a stored turn’s terminal write fails, the stream sends a sanitized error and only announces a terminal outcome if its write succeeds. Store it with the committed blocks and replay it through GET. Interruption or failure before any block is saved only when the conversation already exists. GET keeps the unanswered prompt and terminal outcome. The Hub removes both from subsequent model history before the SDK can combine that prompt with a new one.
- Preserve backend benchmark endpoint-price invariants, distinguish `undefined` (unknown pointer) from `null` (absent value) in `researchFigure`, and keep `company_profile` excerpts verbatim in English.
- Redact internal tool arguments before rendering status steps ([work-steps.ts](../../apps/web/workspace/assistant/work-steps.ts)).
- Record [research-figures.fixture.json](../../apps/web/workspace/assistant/research-figures.fixture.json) with synthetic publications from [test_research_readings.py](../../hub/api/tests/test_research_readings.py). Use `setup` and the bound readers in `test_follow_up_tools_only_read_the_selected_chart_security_and_event` for the TEST position, key moment and headline. Use the company-summary reader for the profile. For earnings, follow `test_published_consensus_delta_keeps_both_dates_and_fiscal_identity` with `analyst(1.0, "2026-01-31T12:00:00Z")` and `analyst()`. Save each complete `reader.read` result under its operation name and run [research-figures.test.ts](../../apps/web/workspace/assistant/research-figures.test.ts) and [chat-reply.test.ts](../../apps/web/workspace/assistant/chat-reply.test.ts).

## Consequences

- Regenerate the affected entries in `research-figures.fixture.json` in the same PR as any change to those research tool outputs.
