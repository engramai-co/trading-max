# ADR-0060: Exposure Region and GICS Sector Taxonomy Overrides

## Status

Accepted

## Context

Default CLDR Chinese region names for Hong Kong, Macao, and the UAE are overly verbose in dense tables and map labels, Yahoo Finance exposes legacy sector labels outside GICS, and provider fundamentals can disagree with security-master GICS classifications used by Look-Through.

## Decision

- Override verbose Chinese CLDR defaults for Hong Kong (`HK`), Macao (`MO`), and the UAE (`AE`) with concise display labels ([exposure-names.ts](../../apps/web/workspace/exposure-names.ts)).
- Use the March 2023 GICS revision as the starting point for sector labels. Keep translations aligned with the [default 2026 GICS nodes](../../hub/backend/src/trading_max/reference/data/gics-nodes-2026.json) and retain the five Yahoo Finance fallback labels.
- Prefer security-master GICS over provider fundamentals on research overview so sector labels stay consistent with Look-Through exposure breakdowns ([research-overview.tsx](../../apps/web/workspace/research-overview.tsx)).

## Consequences

- Region and sector names stay compact and consistent across Markets, Look-Through, and Research.
- Future GICS revisions or new upstream fallback labels require updating `exposure-names.ts` alongside backend classification data.
