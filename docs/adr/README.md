# Architecture decision records

Architecture decision records (ADRs) capture important, non-obvious engineering,
domain, and operational decisions that cannot be read directly from names,
types, and tests.

## Numbering and file naming

Use sequential four-digit prefixes and short lowercase kebab-case slugs:

```text
docs/adr/0001-short-decision-title.md
```

Never reuse a number. When a later decision replaces an earlier one, add a new
ADR and mark the earlier record `Superseded by ADR-NNNN`.

## Format

Keep each record short, specific, and true to the current code. Link to the
relevant source modules or tests from the ADR instead of placing reference
comments inside source files.

```markdown
# ADR-NNNN: Title

## Status

Accepted | Proposed | Deprecated | Superseded by ADR-MMMM

## Context

The facts, constraints, and forces that require a decision.

## Decision

What Trading Max does and any invariants that must hold.

## Consequences

Trade-offs, operational effects, and follow-up work.
```

## Index

No ADRs recorded yet.

| ID | Title | Status |
|---|---|---|
