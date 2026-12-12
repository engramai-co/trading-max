# ADR-0134: Preserve behavior behind lint directives

## Status

Accepted

## Context

Several suppressions describe behavior that cannot be inferred from a rule number.

## Decision

- Mount a lazy workspace drawer closed and open it in the layout effect so Base UI can animate its first paint.
- Poll the OAuth lock because the competing writer can be a different process. Never log raw broker credential-store errors.
- Reject a failed listing candidate or an unreconciled day-opening observation without discarding the other candidates.
- Bind query values separately from generated placeholder lists. Invoke trusted executables directly with argument arrays. URL probes use fixed loopback destinations.

## Consequences

Keep the narrow tool directives. Reconsider them when changing a trust boundary or the first-open sequence.
