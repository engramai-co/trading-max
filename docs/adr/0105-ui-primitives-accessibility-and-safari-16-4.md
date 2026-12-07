# ADR-0105: UI primitives, accessibility behaviour, and Safari 16.4 fallbacks

## Status

Accepted

## Context

`apps/web` supports Safari and iOS Safari 16.4 and later alongside current and previous major versions of Chrome and Firefox (`AGENTS.md`). Several newer web platform capabilities (`:user-invalid`, `container-type: scroll-state`, Invoker Commands) are unavailable on Safari 16.4, `@base-ui/react@1.9.0` omits list-end looping on `Select`, VoiceOver deduplicates identical consecutive live-region updates, CSS Forced Colors Mode (`forced-colors: active`) strips `box-shadow` declarations to `none`, and iOS Safari shrinks and pans `visualViewport` without resizing the layout viewport when the on-screen keyboard opens.

## Decision

1. **Responsive `Table` sticky header, edge cues, and sticky-column focus reveal** (`apps/web/components/ui/table.tsx`, `apps/web/components/ui/table-styles.ts`):
   - Because each table resides inside a horizontally scrollable container (`overflow: auto`), CSS `position: sticky` on `<thead>` binds to that horizontal scrollport instead of the document viewport. Keep the native `<thead>` inside the scrollport and translate it on page scroll via `--tm-table-page-offset`, `--tm-table-header-travel`, and `--tm-table-header-size` so column widths and horizontal scroll stay aligned.
   - Omit `--shell-sticky-height` from body cell `scroll-margin-block-start` because `<html>` already sets `scroll-padding-block` to clear the shell's top bar (`apps/web/app/layout.tsx`).
   - When `CSS.supports("container-type", "scroll-state")` is false (including Safari 16.4, whose overlay scrollbar hides at rest), synchronize `data-more-start` and `data-more-end` edge cues in JavaScript.
   - On `focusin`, run `revealFocusedCell` (RTL-aware, 4 px margin) because browser native focus scrolling cannot see a sticky first-column sibling painted over the focused cell.

2. **`CopyButton` clipboard fallback, VoiceOver repeats, and Invoker Commands** (`apps/web/components/ui/copy-button.tsx`; tested in `apps/web/components/ui/button.test.ts`, `apps/web/e2e/buttons.spec.ts`):
   - Fall through to `document.execCommand("copy")` when `navigator.clipboard.writeText` rejects (for example in non-secure or restricted contexts), not only when the API is missing.
   - Toggle a trailing non-breaking space (`\u00A0`) on consecutive status strings so VoiceOver re-announces repeated copies inside `role="status"`.
   - Use Invoker Commands (`commandForElement` + `CommandEvent`, Safari 26.2+) as progressive enhancement, retaining `onClick` for older browsers down to Safari 16.4 (guarded against double execution).

3. **Required-field validation timing and pointer stability** (`apps/web/components/ui/form-field.tsx`, `useRequiredFields`):
   - Track post-interaction blur and submit attempts in React state to emulate `:user-invalid` on Safari 16.4 (shipped in Safari 16.5), paired with a 500 ms delayed polite live-region announcement on blur.
   - Ignore blur events whose `relatedTarget` is inside `button[type="submit"]` or `button.tm-field-reveal` so inserting an inline error message does not shift the clicked button out from under the pointer before `click` fires.
   - On failed submit, cancel any pending polite blur announcement before focusing the first invalid field so moving focus announces the field's error once via `aria-describedby`.

4. **Control-level keyboard, editing, and native defaults**:
   - `CommandList` (`apps/web/components/ui/command.tsx`): set `tabIndex={-1}` on `<div role="listbox">` so the combobox owns keyboard focus even when the popup is scrollable.
   - `NumericInput` (`apps/web/components/ui/numeric-input.tsx`): normalize pasted text via `ownerDocument.execCommand("insertText", false, normalized)` so native browser undo history is preserved and input flows through `react-number-format`.
   - `SelectContent` (`apps/web/components/ui/select.tsx`; tested in `apps/web/e2e/choice-controls.spec.ts`): wrap `ArrowUp` on the first enabled option and `ArrowDown` on the last enabled option via `event.preventBaseUIHandler()`, leaving interior navigation to `@base-ui/react@1.9.0`.
   - `Input` (`apps/web/components/ui/input.tsx`): revert Tailwind v4 Preflight resets on WebKit native date pseudo-elements so date segments and their selection highlight remain aligned.
   - `Disclosure` (`apps/web/components/ui/disclosure.tsx` paired with `apps/web/app/styles/05-settings-jobs-command.css`): omit `opacity: 0` from reveal keyframes so disclosure content stays visible if a WebView pauses animation on the first frame.
   - `Toaster` (`apps/web/components/ui/toast.tsx`): restrict toasts to optional user-action feedback; workspace status disclosures and error recovery belong inline beside the affected content.

5. **Typography and CJK spacing** (`apps/web/components/ui/empty.tsx`, `apps/web/ui/centered-copy.tsx`):
   - Apply `text-pretty` to `:lang(zh)` empty-state descriptions only at `min-[360px]:` so narrow viewports keep ordinary Chinese line wrapping.
   - Trim unused trailing side-bearing on full-width CJK punctuation (`，。、！？：；）」』`) in centred copy via empirically measured negative `marginInlineEnd` `em` values calibrated to PingFang SC, retaining the visible glyph and typical Han left bearing.

6. **iOS Safari visual viewport and on-screen keyboard handling** (verified in `apps/web/e2e/assistant-sidebar.spec.ts`, `apps/web/e2e/navigation.spec.ts`):
   - Because iOS Safari keeps `window.innerHeight` unchanged while shrinking and panning `window.visualViewport` (where panning alone emits only a `scroll` event), full-screen phone sheets and dialogs listen to both `visualViewport` `resize` and `scroll`.
   - Paint the keyboard background strip (`.mx-assistant-keyboard-fill`) down to the screen edge behind the translucent keyboard (including landscape, where the keyboard can exceed twice the visible height).
   - Ignore `visualViewport` shrinks caused by pinch zoom (`scale > 1`) so sheet layout remains intact.

7. **Forced-colors keyboard focus outlines on interactive treemap and heat tiles** (`apps/web/app/shadcn-theme.css:432-479`, `.tm-tile-interactive`; verified in `apps/web/e2e/sectors.spec.ts:215-222, 773-785`):
   - Do not rely on `box-shadow` alone to show keyboard focus (or selection) on treemap/heat tiles (`.mx-sector-block` in `apps/web/workspace/sectors-map.tsx:208`, `.mx-overview-sector` in `apps/web/workspace/overview-sectors.tsx:433,540`, and index tiles in `apps/web/workspace/research-index.tsx:521`). Even a high-contrast `box-shadow` ring in ordinary themes is stripped to `none` under CSS Forced Colors Mode (`@media (forced-colors: active)`), making keyboard focus invisible.
   - Paint a real inset CSS `outline` on `:focus-visible` (`2px solid var(--ring)`, `outline-offset: -2px`; overridden under `forced-colors: active` to `2px solid Highlight`, `outline-offset: -4px`) alongside a `::after` `border` (`2px solid ButtonText` on `[aria-pressed="true"]` under `forced-colors: active`) so both focus and pressed selection remain visible in forced-colour themes. The E2E tests enforce `outlineStyle !== "none"` and `outlineWidth >= 2` under `forcedColors: "active"`.

## Consequences

- Shared UI primitives work consistently down to Safari/iOS Safari 16.4 with zero extra single-feature polyfill dependencies.
- Changing the primary CJK font family requires re-measuring the PingFang SC optical margins in `centered-copy.tsx`.
- JS fallbacks (`useRequiredFields`, `needsCueFallback`, `execCommand` copy) can be simplified only when the minimum supported Safari version advances past the respective platform baselines (or if `@base-ui/react` adds native `Select` focus looping).
