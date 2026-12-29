# ADR-0040: Fail-Closed Chinese Company-Summary Restatement Verification

## Status

Proposed

## Context

When generating Simplified Chinese company summaries from a company's own English business description (`SUMMARY_PROMPT` in [research_roles.py](../../hub/api/trading_max_api/agent/research_roles.py)), Trading Max verifies every restated line with `faithful()` in [restatement.py](../../hub/api/trading_max_api/agent/restatement.py) before displaying or saving it. Because ambiguous source phrasing can tempt an LLM to invent precision, guess an unnamed dollar currency, or copy ordinary English words verbatim, the verifier applies strict fail-closed rules that are stricter than human paraphrasing.

## Decision

1. **Suppress all numerals when a source sentence contains an unreadable or inexact quantity:** If `english_quantities()` flags that an English sentence states a number it cannot parse into an exact value (such as `"one and a half million"` or `"millions"`), `_quantities_agree()` rejects *any* quantity in the Chinese line—including exact numerals that appear elsewhere in the same sentence—so approximate wording cannot be converted into fabricated precision (`test_restated_quantities_and_names_equal_the_sentence`).
2. **Forbid naming a specific currency for unqualified symbols:** A bare `$` does not identify which dollar currency (`USD`, `HKD`, `TWD`, `AUD`, `CAD`, `SGD`, `NZD`) is meant, and bare `¥` or `元` are similarly ambiguous. `_same_currency()` allows omitting the currency unit in Chinese (`line is None`), accepts `$` only when the source explicitly specifies `USD`, accepts `¥` or `元` only when the source specifies `CNY`, and rejects naming a specific dollar unit (such as `美元`) when the source wrote only `$` (`test_restated_quantities_and_names_equal_the_sentence`).
3. **Treat Title Case sentences as naming no proper nouns:** Latin-script words in the Chinese line are allowed only when copied verbatim from proper-noun spans returned by `name_spans()`. Capitalization is treated as evidence of a proper noun only in sentence-case sentences (`_sentence_case()`); when an entire source sentence is written in Title Case, `name_spans()` returns `[]` so ordinary English words cannot be left untranslated, while a full Simplified Chinese restatement remains accepted (`test_restated_quantities_and_names_equal_the_sentence`).

## Consequences

- The [chat verifier](0054-assistant-verified-grounding.md) can request one repair before saving the first block. Once the [preset turn](0171-maxai-preset-turns.md) returns its blocks, a failed `faithful()` check ends the [reading](../../hub/api/trading_max_api/agent/readings.py) with `provider_invalid_output`. The Hub leaves the failed summary out of the cache. The caller can request a new reading.
- Valid English sentences that mix `"millions"` with an exact count (for example `"in 12 markets"`) must be restated qualitatively in Chinese without numerals until or unless the verifier supports clause-scoped quantity alignment.
- Company-summary restatement rules evolve independently from provider SDK baselines and offline MaxAI-Bench calibration sets.
- References: [restatement.py](../../hub/api/trading_max_api/agent/restatement.py), [research_roles.py](../../hub/api/trading_max_api/agent/research_roles.py), [test_company_summary.py](../../hub/api/tests/test_company_summary.py).
