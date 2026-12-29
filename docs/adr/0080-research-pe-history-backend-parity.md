# ADR-0080: Research P/E History Parity with Backend

## Status

Accepted

## Context

Trailing and NTM P/E history charts display capped multiples, break lines across regime jumps, and compute historical percentile ranks. If client thresholds, percentile inclusion rules, or fallback series pooling drift from the Hub's screening logic, chart disclosures contradict server-calculated `latestPercentile` values.

## Decision

- [Trailing P/E screening](../../hub/backend/src/trading_max/research/trailing_pe.py#L90-L116) withholds multiples below 1× or above 400×. If the multiple changes by a factor greater than five across an earnings boundary, withhold the new segment. Mirror `MEANINGFUL_PE_CAP` and `SEGMENT_JUMP` as `PE_CAP` and `SEGMENT_JUMP` in [research-pe-history.tsx](../../apps/web/workspace/research-pe-history.tsx#L33-L34).
- [NTM percentile samples](../../hub/backend/src/trading_max/research/forward_pe.py#L106-L114) include only observations from the latest source, keeping consensus separate from the `yahoo-forward-pe` fallback. The [chart readout](../../apps/web/workspace/research-pe-history.tsx#L101-L119) counts ties with `<=` to match [`bisect_right`](../../hub/backend/src/trading_max/research/trailing_pe.py#L331-L341).
- Keep midpoint `null` break separators off keyboard and pointer navigation via dual series, and let `belowFloor` (`< 1×`) fall through to generic `"Not meaningful"` copy.

## Consequences

- Duplicating `PE_CAP` and `SEGMENT_JUMP` introduces cross-layer coupling: editing thresholds in `trailing_pe.py` requires updating `research-pe-history.tsx` in the same pull request.
