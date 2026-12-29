# ADR-0124: Offline agent judging for MaxAI-Bench Suite B

## Status

Accepted

## Context

Suite A grades tool-call trajectories. Suite B needs to judge the reliability of the final MaxAI answer across changes to the tool surface. Q51 selects Anthropic and Google judge agents run by the benchmark operator. The local harness needs reproducible checks, blinded judge input and an auditable import.

## Decision

- Use the first two Suite A attempts per question. Export the visible blocks with their citations, the exact source sentences verified during streaming, and the issued facts and authorized observations. Replay the Hub's verifier to check each rendered block, its citations and authorized scopes. Keep the trajectory score independent.
- Accept `public_research` facts independently of account access, following [ADR-0126](0126-maxai-fact-evidence-kinds.md). Private facts require an authorized account scope and every component of an aggregate. Reject unknown scopes. Apply the same rule to cited slots and the evidence sent to the judge.
- Send only questions, relevant page context, final answers and authorized synthetic receipts to the judge. Bound each receipt’s data in bytes and mask model names with a fixed word list. Shuffle the entries, assign random IDs, and keep question IDs, candidate routes and calibration labels in a local mapping. Answer evidence stays in the source report for review. Record the rubric version and SHA-256 digest. Import checks the declared family against the operator’s judge snapshot.
- Bind the local mapping to the exact source file bytes with `source_sha256`. Verify the digest before importing verdicts and include it in the result and review queue so reviewers can detect later replacements at the same path.
- Import each structured verdict against the expected ID set. Reject same-family judging and leave missing or invalid verdicts ungraded. Passing requires all three binary grades, with naturalness reported separately. Review every failure and ungraded answer plus a reproducible 10% sample of passing answers.
- Calibrate with validation cases and opposite-family human labels or constructed labels. Include deliberately wrong answers so the metrics measure the judge's ability to catch them. Require both supported languages to meet the calibration thresholds.

## Consequences

The harness runs without credentials, live inference or a judge budget ledger. CI exercises the anonymous handoff with Pydantic AI's local test model. The operator can run both judges on a common validation set of constructed or third-family candidate answers, then record their results against the same rubric. MX-22 supplies the standard set.
