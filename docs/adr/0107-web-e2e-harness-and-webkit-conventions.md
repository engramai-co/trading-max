# ADR-0107: Web performance benchmarks, Playwright harness, and WebKit test conventions

## Status

Accepted

## Context

`apps/web` verifies loading performance, rendering budgets, print/PDF output, IME input, keyboard navigation, and mobile gestures across Chromium and WebKit (desktop and phone projects) using Playwright. Browser engines legitimately diverge in keyboard traversal defaults, IME composition events, compositor readback during accelerated transitions, touch-event constructors, PDF export APIs, and `document.fonts.ready` timing when scripts are blocked. Naive benchmark timing or tracing also introduces harness overhead that distorts real main-thread budgets.

## Decision

1. **Synthetic loading benchmarks and milestone probes** (`apps/web/tests/loading/loading.bench.ts`, `apps/web/tests/loading/milestones.ts`):
   - Confirm server readiness solely from the spawned standalone child process's stdout/stderr so tests never attach to another unrelated local service on the port.
   - Apply network deny rules at the browser context level (`context.route` / `context.routeWebSocket`) so even a popup's first request is isolated.
   - Start rail-navigation scenarios from a loaded Overview (`scenarios[0]`), except Overview itself, which starts from Holdings (`scenarios[1]`).
   - Arm the navigation timer in a capture-phase `click` listener before Next.js or React handles the event, and evaluate completion conditions inside the browser via `waitForFunction` so Playwright IPC transport latency does not inflate milestones.
   - Allow real content to satisfy the `structure` milestone when a fast response replaces its skeleton before the first visible frame, and clamp direct-load milestones to native `first-contentful-paint` because layout can settle before the browser presents content.

2. **Chart and large-table CPU profiling rules** (`apps/web/e2e/chart-performance.spec.ts`, `apps/web/e2e/look-through-timing.spec.ts`, `apps/web/e2e/look-through.spec.ts`):
   - Gate 4× Chromium CPU millisecond/LoAF performance thresholds (`@perf`) behind `TRADING_MAX_RUN_PERF_E2E=1` (also accepting `CHART_BENCH=1` in `chart-performance.spec.ts`) so default E2E runs verify load-independent structural invariants while real-machine timing budgets run opt-in on an unlocked, low-load machine.
   - Under 4× Chromium CPU throttling, measure the 16.7 ms p95 crosshair frame budget from synchronous `pointermove` work plus wrapped `requestAnimationFrame` callbacks, deliberately excluding inter-frame timer waits and browser paint/compositing time.
   - In `look-through-timing.spec.ts`, disable Playwright tracing at file top level (`trace: "off"`) so DOM snapshots do not instrument main-thread traversal across 5,100 rows, defer `staleRow.checkVisibility()` past the commit microtask (`rAF` + `setTimeout(..., 0)`) because calling it inside a `MutationObserver` microtask forces a synchronous ~33 ms pre-paint style check through `content-visibility: hidden`, and dispatch the default structural suite's mid-expansion (`late`) filter input from an in-page `MutationObserver` as soon as the target mounted count is reached while still pending (eliminating cross-process IPC races; `@perf` retains real `page.keyboard.insertText` input and its original 4× CPU budgets). `look-through.spec.ts` inherits the project's default `retain-on-failure` trace because Playwright only permits `test.use({ trace })` at file top level, and its overlapping-search test dispatches both inputs within the same browser task only after verifying the first input marked the result list `inert` while the committed `data-company-filter-key` still reflects the previous query.

3. **Safari/WebKit IME composition and event-delegation verification** (`apps/web/e2e/navigation.spec.ts`):
   - Guard and test both confirming `Enter` during composition (`isComposing: true`) and Safari/WKWebView's post-`compositionend` confirming `Enter` (`isComposing: false, keyCode: 229`), which otherwise emits `keypress` and triggers WebKit's native implicit form submit.
   - Because Playwright WebKit lacks CDP `Input.imeSetComposition`, drive real CDP IME (plus `windowsVirtualKeyCode: 229`) on Chromium and synthetic cancelable `CompositionEvent` + `keydown`/`keypress`/`keyup` sequences on WebKit. Yield two animation frames before dispatching `Escape` so Base UI completes its post-`compositionend` cleanup guard.
   - Observe `event.defaultPrevented` on `window` in the bubble phase (after React's root delegated `onKeyDown` listener runs).
   - Click already-visible sticky header triggers via `boundingBox()` + `page.mouse.click(x, y)` so Playwright does not auto-scroll the document to push the trigger past root `scroll-padding-top`.

4. **Cross-engine keyboard traversal conventions** (`apps/web/e2e/assistant-sidebar.spec.ts`, `decision-review.spec.ts`, `look-through.spec.ts`, `research-technicals.spec.ts`):
   - Because macOS Safari/WebKit skips buttons during default `Tab` traversal unless full keyboard navigation is enabled, gate next-button assertions on `browserName !== "webkit"`, use `Alt+Tab` (`Option-Tab`) for full page traversal in WebKit, or assert focus leaves a roving-tabindex matrix rather than pinning one specific downstream button.
   - When pressing `Tab` from the final control of the non-modal MaxAI dock, focus can exit into browser chrome before cycling; verify focus left the dock and then explicitly focus an unrelated workspace control before asserting recovery does not steal focus.

5. **WebKit layout, compositor, touch, undo, and download test conventions**:
   - `navigation.spec.ts`: gate computed `-webkit-text-size-adjust` reads to Chromium because Playwright's WebKit leaves that computed property empty.
   - `overlay-behaviour.spec.ts`: compare `offsetTop` directly during live WebKit accelerated transitions (because `getBoundingClientRect().top` and `getComputedStyle().transform` can sample different instants within one `rAF`), and tolerate at most one pre-settlement sample regression when `transitionrun === 1` and `transitioncancel === 0`. Construct synthetic mobile swipe gestures via `new TouchEvent(...)` + `Object.defineProperties` because Mobile WebKit does not support `new Touch(...)`.
   - `index-foundation.spec.ts`, `index-research.spec.ts`, `sectors.spec.ts`: run native WebKit width and phone WebKit scroll-restoration specs inside the `mobile` WebKit project rather than calling `webkit.launch()` inside `desktop`, so `desktop` stays Chromium-only and WebKit specs avoid cold browser launches. The two 1100 px desktop WebKit width specs create a context with `devices["Desktop Safari"]` plus explicit `viewport` and `screen` overrides (so they do not inherit iPhone UA, touch, `isMobile`, or scale factor), while the phone scroll-restoration spec uses the `mobile` project's iPhone `page` fixture directly.
   - `overview-loading.spec.ts`: while holding `/_next/static/*.js` scripts pre-hydration, install an in-page post-paint frame observer (`requestAnimationFrame` + `MessageChannel`) before reload to start recording as soon as `.mx-ledger-pending` participates in layout (retaining zero-height frames), confirm both bootstrap and hydrated phases are captured, and assert every recorded sample upon stopping collection against the 0 px (valid cache) and 2 px (count fallback) tolerances alongside the bootstrap ledger reservation state (`data-mx-boot-ledger-measured` or `--mx-boot-ledger-rows-size`), rather than calling `document.fonts.ready` (which WebKit can defer until blocked scripts finish) or polling until a bad first frame self-corrects.
   - `research-reading.spec.ts`: expect `getComputedStyle(thead).position === "static"` in WebKit even when positioned (assert `sticky` on inner `th`).
   - `choice-controls.spec.ts`: poll across `rAF` ticks for newly appended iframes because WebKit can report `innerWidth === 0` before layout settles.
   - `option-readings.spec.ts`: seed numeric baselines via a controlled `ArrowUp` step after `fill()` so WebKit has no setup typing transaction left on its native undo stack.
   - `sectors.spec.ts`: dispatch a touch `pointerdown` and wait two `rAF` ticks before `row.tap()` to reproduce real mobile WebKit framing between touch start and tap.
   - `chart-controls.spec.ts`: skip PNG `download` event assertions on Mobile WebKit, which can preview generated images inline instead of emitting a native download.

6. **Print, PDF, animation, and CSS inspection patterns**:
   - `research-seasonality-print.spec.ts`, `seasonality-print.ts`: override `browserName: "chromium"` on the mobile print spec because only Chromium supports native `page.pdf()`, and measure horizontal pixel spans above legend-swatch width (`> 90` px stock, `> 100` px benchmark) so same-colour legend swatches cannot mask missing plotted strokes.
   - `choice-controls.spec.ts`: evaluate fractional CSS breakpoints (such as `767.5 px`) by cloning stylesheets with pixel `@media` widths doubled into a `1535 px` iframe (browsers round iframe viewports to whole pixels), and test mid-flight indicator reselections deterministically by pausing WAAPI animations and setting `currentTime = duration / 4`.
   - `holding-market-closed.spec.ts`: clone the screen-mounted holdings tree into a probe before resizing for `print` media emulation, mirroring real browsers that change print viewport width without remounting React.
   - `overview-phone.spec.ts`, `decision-review.spec.ts`: exclude descendants of closed `details:not([open])` (except direct `<summary>`) from hit-area overlap checks because some engines retain layout boxes for unreachable disclosure content; rely on Chromium's native Scroll-to-Text-Fragment reveal path to verify closed `<details>` searchability.
   - `local-onboarding.spec.ts`: inspect `document.styleSheets` CSSOM rules for separate `<progress>` vendor pseudo-elements because `getComputedStyle` cannot read internal progress fills.

## Consequences

- Cross-engine Playwright suites stay deterministic and free of wall-clock flakiness without weakening assertions on real application invariants.
- Native PDF printing is verified on Chromium only; WebKit-specific print pagination quirks are outside `page.pdf()` coverage.
- Profiling tests reflect application main-thread cost rather than Playwright tracing or synchronous `checkVisibility()` observer overhead.
