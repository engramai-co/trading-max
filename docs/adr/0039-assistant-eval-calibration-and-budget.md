# ADR-0039: Offline MaxAI-Bench Evaluation Calibration Provenance and CJK Wire Budgeting

## Status

Partially superseded (Q49). Suite A scores tool trajectories and [Suite B](0124-maxai-suite-b-agent-judging.md) now calibrates judges and scores answers. The MX-13 calibration replay is historical. The CJK request budget check remains active.

## Context

SDKs can encode the same prompt with different spacing or Unicode escapes, changing its apparent size. Separately, the retired MX-13 gate used 54 answer pairs to measure errors in the original rule grader.

## Decision

1. **Measure compact UTF-8 JSON consistently.** The adapter projection and pre-transmit hook use the same byte counter for API billing. It counts separators only where required and preserves whitespace inside strings. Parsing the SDK body first lets `你好` and its Unicode escapes count equally. The hook blocks requests above the reservation and uses the raw byte count for non-JSON bodies. [Wire budget tests](../../hub/api/tests/test_assistant_eval_wire_budget.py) cover the exact boundary. [Codex subscription billing](0125-suite-a-subscription-budget.md) still reserves a request slot.
2. [assistant_eval_calibration.py](../../tools/assistant_eval_calibration.py) preserves the historical rule-grader results in `legacy_rule_grader_reference`. Round 5 passed 22 correct answers and blocked 11 wrong answers across 26 pairs, with both decisions right on 7 pairs. Round 6 passed 14 correct answers and blocked 16 wrong answers across 28 pairs, with both right on 2 pairs.

## Consequences

Escaping alone does not increase the measured input. Suite B evaluates calibration separately for English and Simplified Chinese using its own validation cases.
