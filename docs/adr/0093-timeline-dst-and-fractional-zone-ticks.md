# ADR-0093: Presentation-Only DST and Fractional-Offset Timeline Ticks

## Status

Accepted

## Context

Intraday timeline axes render wall-clock hour labels across user time zones including fractional-hour offsets (such as `Asia/Kathmandu` `+05:45`) and daylight-saving transitions where a wall-clock hour is skipped (spring forward) or occurs twice (fall back). Blindly interpolating between adjacent points bridges folded weekend closures, while labelling skipped or duplicated hours confuses axis reading.

## Decision

- Keep calendar indexing in `timeline-labels.ts` strictly presentational; plotted data values and coordinates are never altered ([timeline-labels.ts](../../apps/web/workspace/timeline-labels.ts), [timeline-axis.test.ts](../../apps/web/workspace/timeline-axis.test.ts)).
- For fractional-hour time zones (e.g. `:45` offsets), interpolate hourly tick positions only when `gap <= 3_600_000` ms so weekend closures folded on the axis are never interpolated across.
- Format each interpolated instant in the selected time zone and keep only whole local hours. Skip missing spring-forward hours, deduplicate repeated fall-back hours, exclude unrounded trailing slots from wall-clock hour divisors, and attach an explicit date label on interior `00:00` crossings.

## Consequences

- Intraday axes remain readable and honest across DST seams and non-integer UTC offsets without distorting series geometry.
- Because this record is isolated from workspace time-zone fallbacks, swapping ECharts tick generation supersedes only this ADR.
