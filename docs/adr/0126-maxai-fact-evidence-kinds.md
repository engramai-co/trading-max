# ADR-0126: MaxAI fact registration by evidence kind

## Status

Accepted

## Context

Verified chat replies need the exact published field behind each number or date.
A tool can expose more than one view, and the same observation must keep its
identity when the model-facing tool name changes.

## Decision

- Register eligible row paths, units, time and basis metadata, citation
  arguments, and authorization in the Hub's fact registry. The stable
  `evidence_kind` is the existing operation name in saved citations. A future
  tool with multiple views supplies the registered operation for the view it
  executed.
- Keep published research under `public_research`. Check private rows against
  the turn's authorized account scopes.
- Assign slot numbers in submission order after parallel reads. Store only the
  slots that fit the tool response budget, with a publication ID, evidence ID,
  and exact field pointer for each citation.

## Consequences

The registry covers portfolio overview, holdings, position detail, period
performance, research lenses, earnings, the upcoming calendar, data freshness,
review patterns, look-through exposure, benchmark comparison, and holding FX
attribution. Review counts require complete account coverage. Holding FX
citations open the retained P&L chart at both valuation endpoints of a published
one-day or five-day attribution window.
