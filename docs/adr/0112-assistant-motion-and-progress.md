# ADR-0112: MaxAI Progress Motion, AI Elements Primitives, and Screen-Reader Pacing

## Status

Accepted

## Context

MaxAI previously showed a static placeholder before answers arrived, stopped animating the running tool icon, collapsed or replaced the streaming container at completion (allowing layout and scroll jumps), dropped tool steps when a finished reply failed citation verification, ignored Pydantic AI v7 `interrupted` tool metadata on history reload, dropped keyboard focus to `document.body` or off-screen elements on Retry, and throttled `useChat` updates at 48 ms.

Upstream [Vercel AI Elements](https://github.com/vercel/ai-elements/tree/6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12) (commit `6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12`, Apache License 2.0, Copyright 2023 Vercel, Inc.) targets Radix UI (`@radix-ui/react-use-controllable-state`, `asChild`, `data-[state=open]`), depends on `motion` for `Shimmer` (animating `background-position` with raw `#0000` hex and no `prefers-reduced-motion` fallback), and no longer publishes `loader.json`.

## Decision

- Adapt only the product-used primitives (`Loader`, `Shimmer`, and `ChainOfThoughtStep`) locally in [`apps/web/components/ai-elements/`](../../apps/web/components/ai-elements/) without Radix UI, `motion`, or unused collapsible wrappers (completed work steps keep native `Disclosure`), and record upstream commit, Apache-2.0 attribution, and rewrite scope in [`THIRD_PARTY_NOTICES.md`](../../THIRD_PARTY_NOTICES.md) and [`apps/web/components/ui/README.md`](../../apps/web/components/ui/README.md).
- Define MaxAI motion in [`apps/web/app/shadcn-theme.css`](../../apps/web/app/shadcn-theme.css) using compositor-only properties (`opacity` and `transform`) gated inside `@media (prefers-reduced-motion: no-preference)` with `forced-colors` fallbacks: `mx-assistant-spin` (650 ms linear `rotate`), `mx-assistant-shimmer` (1800 ms linear `translateX` on an `aria-hidden` clipped highlight layer over static base text, never animating `background-position`), `mx-assistant-step-in` (180 ms), and `mx-assistant-answer-in` (200 ms, `cubic-bezier(0.23, 1, 0.32, 1)`).
- Derive live turn phases in [`turn-phase.ts`](../../apps/web/workspace/assistant/turn-phase.ts) directly from Vercel AI SDK v7 SSE parts without changing `hub/api` wire chunks: inter-tool waits stay in `thinking`, while `verifying` appears only after all running tools finish and final answer text (`text-start`) begins after the last tool part.
- Classify tool outcomes in [`work-steps.ts`](../../apps/web/workspace/assistant/work-steps.ts) as `running`, `complete`, `recovered`, `failed`, `interrupted`, or `unavailable`. Mark `recovered` only via explicit recovery/call-ID links or a strictly later model step (`step-start`, preserved across merged history messages in [`evidence.ts`](../../apps/web/workspace/assistant/evidence.ts)) matching the failed call's query subject (allowing view/parameter correction without misclassifying same-batch or out-of-order sibling queries). Map Pydantic AI v7 `callProviderMetadata.pydantic_ai.outcome === "interrupted"` to `interrupted`.
- Preserve tool-only parts in `TurnRecord.workStepsMessage` inside [`turn-state.ts`](../../apps/web/workspace/assistant/turn-state.ts) when a finished reply fails citation verification so failed tool steps remain inspectable while keeping `frozenAssistant` null and strict `verifiedLines` withholding unchanged.
- Drive `[data-assistant-announcement]` through a shared `(attemptId, phaseKey)` state machine ([`status-announcer.tsx`](../../apps/web/workspace/assistant/status-announcer.tsx)) rendering a persistent `role="status" aria-atomic="true"` live region without debounce cancellation, separating visible concurrent tool counts from spoken primary-tool text and re-keying distinct sequential calls to the same tool.
- Keep one persistent `[data-turn-body]` container per assistant turn across streaming and settled states in [`sidebar.tsx`](../../apps/web/workspace/assistant/sidebar.tsx), disable viewport auto-scroll on completion, retain measured turn height across settlement, compensate `scrollTop` against the visible reading anchor in `useLayoutEffect`, reduce `useChat` throttle from 48 ms to 16 ms, flip visual `busy` synchronously from `turnStore.active`, and scroll off-screen Retry focus targets inside `.mx-assistant-transcript` before focusing (falling back to the visible composer) in [`focus.ts`](../../apps/web/workspace/assistant/focus.ts).

## Consequences

- MaxAI preserves layout and reading position across settlement, avoids per-frame text repaints during shimmer, retains failed/interrupted tool step visibility, and emits deterministic screen-reader announcements without adding dependencies or changing the backend SSE contract.
- The `≤ 100 ms` p95 visual feedback budget (measured separately for Send, Stop, tool start, and verifying across 30 synthetic rounds with real Playwright input, visibility checks, and two-frame paint sampling in [`assistant-motion-latency.spec.ts`](../../apps/web/e2e/assistant-motion-latency.spec.ts)) is a target to be verified in real browser Playwright runs by the integrator.
- Existing `details.mx-assistant-steps` disclosure semantics and Playwright selectors remain intact.
