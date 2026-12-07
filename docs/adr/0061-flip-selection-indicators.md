# ADR-0061: Viewport-Space FLIP Selection Indicators

## Status

Accepted

## Context

Animating tab and navigation selection indicators from raw offset boxes jumps when parent drawers run entrance transforms, when a second click interrupts an in-flight transition, or when localized label text resizes.

## Decision

- Measure FLIP selection indicators in viewport space with anchor cancellation, continue mid-flight transitions from the rendered position, read unscaled layout offsets during parent entrance transforms, defer measurement on label-only edits via `ResizeObserver`, and gate capture on reduced motion ([selection-indicator.ts](../../apps/web/workspace/selection-indicator.ts), [selection-indicator.test.ts](../../apps/web/workspace/selection-indicator.test.ts), [navigation-group.tsx](../../apps/web/workspace/navigation-group.tsx)).

## Consequences

- Selection slides stay aligned under drawer transforms and fast clicks, and drop to instant transitions under `prefers-reduced-motion`.
- Replacing JS FLIP indicators with native CSS anchor positioning supersedes only this record.
