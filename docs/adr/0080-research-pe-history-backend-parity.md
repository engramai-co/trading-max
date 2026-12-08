# ADR-0080: Research P/E History Parity with Backend

## Status

Accepted

## Context

Trailing and NTM P/E history charts display capped multiples, break lines across regime jumps, and compute historical percentile ranks. If client thresholds, percentile inclusion rules, or fallback series pooling drift from the Hub's screening logic, chart disclosures contradict server-calculated `latestPercentile` values.

## Decision

- Mirror `MEANINGFUL_PE_CAP` and `SEGMENT_JUMP` from [trailing_pe.py](../../hub/backend/src/trading_max/research/trailing_pe.py) as `PE_CAP` and `SEGMENT_JUMP` in [research-pe-history.tsx](../../apps/web/workspace/research-pe-history.tsx#L33-L34).
- Filter NTM percentile samples strictly to `point.segment === latest?.segment` so consensus NTM series are never pooled with `yahoo-forward-pe` fallback points, and compute empirical CDF percentiles using inclusive `<=` to match server `latestPercentile`.
- Keep midpoint `null` break separators off keyboard and pointer navigation via dual series, and let `belowFloor` (`< 1×`) fall through to generic `"Not meaningful"` copy.

## Consequences

- Duplicating `PE_CAP` and `SEGMENT_JUMP` introduces cross-layer coupling: editing thresholds in `trailing_pe.py` requires updating `research-pe-history.tsx` in the same pull request.
