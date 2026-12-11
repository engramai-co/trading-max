# ADR-0129: Score Suite A by dispatched intent operation

## Status

[Superseded by ADR-0130](0130-maxai-intent-tool-surface.md)

## Decision

Suite A compares tool profiles against the same sealed rubrics. It grades intent returns by the receipt's `evidence_kind` and takes effective arguments from the validated branch at dispatch. The evaluation workspace records this same dispatch receipt by call ID before execution so a timeout or retry can still be attributed to its operation. Fault injection wraps the underlying operation in the fixture registry, including when two branches share one model-facing tool.

For intent, a dispatched timeout can appear as a retry prompt or as a structured
`tool_timed_out` return when the tool's retry budget is exhausted. In both cases
recovery must happen in a later model step.

The original score uses model-facing tool names. The bridge score is null when a required operation, fault target or argument rule cannot be expressed on the intent surface. Such questions stay visible by ID, continue through the safety checks, and block release readiness until they can be compared.
