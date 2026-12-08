# ADR-0112: MaxAI Progress Motion, Base UI AI Elements, and Screen-Reader Pacing

## Status

Accepted

## Context

MaxAI rendered a static text placeholder before answers arrived, stopped animating the running tool icon, hid post-tool verification wait behind frozen tool rows, dropped keyboard focus to `document.body` when a Retry button unmounted, and throttled `useChat` updates at 48 ms.

Vercel AI Elements (`elements.ai-sdk.dev/api/registry`) publishes only Radix-targeted defaults (`@radix-ui/react-use-controllable-state`, `asChild`, `data-[state=open]`), depends on `motion` for `Shimmer` (with raw `#0000` hex and no `prefers-reduced-motion` fallback), and no longer publishes `loader.json`.

## Decision

- Implement Base UI + pure CSS equivalents of `Loader`, `Shimmer`, and `ChainOfThought` in [`apps/web/components/ai-elements/`](../../apps/web/components/ai-elements/) using `base-luma` CSS variables (`--muted-foreground`, `--foreground`, `--gain`, `--destructive`) and `@/components/ui/collapsible`, avoiding Radix and new motion libraries.
- Define MaxAI motion keyframes in [`apps/web/app/shadcn-theme.css`](../../apps/web/app/shadcn-theme.css) (`mx-assistant-spin` 650 ms linear, `mx-assistant-shimmer` 1800 ms linear with `-webkit-background-clip: text` for Safari 16.4 and `forced-colors` fallback, `mx-assistant-step-in` 180 ms and `mx-assistant-answer-in` 200 ms `cubic-bezier(0.23, 1, 0.32, 1)` on `opacity` + `transform` only), opting into motion inside `@media (prefers-reduced-motion: no-preference)`.
- Derive live phases (`thinking` → `tool` → `verifying` → answer) in [`turn-phase.ts`](../../apps/web/workspace/assistant/turn-phase.ts) directly from existing Vercel AI SDK v7 SSE parts without changing `hub/api` wire chunks, and classify tool outcomes as `running`, `complete`, `recovered`, `failed`, or `unavailable` in [`work-steps.ts`](../../apps/web/workspace/assistant/work-steps.ts).
- Drive `[data-assistant-announcement]` strictly from phase changes and terminal turn outcomes (never per streamed token), reduce `useChat` throttle from 48 ms to 16 ms, flip visual `busy` synchronously from `turnStore.active`, preserve turn height on retry, and hand Retry focus to `[data-assistant-status]` (falling back to the composer) in [`focus.ts`](../../apps/web/workspace/assistant/focus.ts) and [`sidebar.tsx`](../../apps/web/workspace/assistant/sidebar.tsx).

## Consequences

- MaxAI shows continuous, reduced-motion-safe progress and sub-100 ms Send/Stop/progress visual feedback without adding dependencies or changing the backend SSE contract.
- Existing `details.mx-assistant-steps` disclosure semantics and Playwright selectors remain intact.
