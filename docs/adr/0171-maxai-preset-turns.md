# ADR-0171: Generate daily briefs, company summaries and valuation drafts as MaxAI turns

## Status

Accepted

## Context

The three generators used different model outputs and could bypass the
[chat verifier](0054-assistant-verified-grounding.md). Their pages already have
typed bilingual readings and an editor that reviews individual assumptions.

## Decision

Run one fixed question per task through the shared assistant agent. Restrict
each turn to the pinned read tools it needs. Use a fresh fact table and the
chat block committer with an in-memory conversation store. Only a complete
verified answer can enter a page cache. No preset enters chat history.

- A daily slot represents a whole tool observation, keeping the two languages,
  benchmark variants, coverage and linked calendar entries together.
- Company slots identify original sentences and their numeric or abbreviated
  excerpts. Check the rendered Chinese against that same English sentence
  using [ADR-0040](0040-company-summary-chinese-restatement.md).
- The valuation tool computes scenarios from disclosed candidates. Require
  one verified per-share block per scenario from the same evaluation. The
  editor still recomputes locally with private edits and requires field review
  before saving. Keep the existing draft and maintenance audit identifiers.

## Consequences

The reading stream publishes verified lines. The draft stream reports progress
until all scenarios pass, then returns the set together. Other page readings
keep their existing selection path. Background generation writes no
[MaxAI chat traces](0169-maxai-tracing.md).

Only completed scheduled readings consume the London-day brief quota.
A nonblocking file lock admits one background writer per Hub database.
The writer keeps the slot and London day in memory during generation, then
commits the reading and its quota entry in one SQLite transaction. If the
process exits early, the OS releases the lock and the next sweep can retry
while the publication is eligible. Earlier quota entries are preserved.

Exhaustion skips publication scans. Model limits stop the current sweep
without counting a failure. Other errors stop retries for that target after
three failures in the same process and London day. Only the third is logged.
[Provider accounting](0145-model-spending-limits.md) still charges actual
requests independently of the brief quota.
