# ADR-0098: Safari and iOS Safari 16.4 WebKit Compatibility Floor

## Status

Accepted

## Context

Safari/iOS Safari 16.4+ lacks `AbortSignal.any`, emits late IME `keyCode === 229` events, drops table semantics on `display: grid` rows, mis-orders microsecond offset timestamps, skips arrow scrolling on overflow regions, and overscrolls negative.

## Decision

- Combine caller abort signals and timers in `withTimeoutSignal` without `AbortSignal.any`, separating `readApi` timeouts from cancellations ([abort.ts](../../apps/web/workspace/abort.ts), [data.ts](../../apps/web/workspace/data.ts)).
- Ignore late IME confirmations (`keyCode === 229`) on form Enter and shortcut handlers ([settings-styles.ts](../../apps/web/workspace/settings-styles.ts), [shortcut-platform.ts](../../apps/web/workspace/shortcut-platform.ts), [command-palette.tsx](../../apps/web/workspace/command-palette.tsx)).
- Pin overlays to `visualViewport` above the soft keyboard (bailing out when pinch-zoom `scale !== 1`), and clamp negative rubber-band overscroll on sticky headers ([overlay.tsx](../../apps/web/workspace/overlay.tsx), [shell.tsx](../../apps/web/workspace/shell.tsx)).
- Observe `parentElement` when elements switch to `display: inline`, handle `ArrowLeft`/`ArrowRight` scrolling explicitly on overflow regions, and retain explicit ARIA table roles on grid-styled phone tables ([research-header.tsx](../../apps/web/workspace/research-header.tsx), [performance-return-grid.tsx](../../apps/web/workspace/performance-return-grid.tsx)).
- Split microsecond remainders from `Date.parse` in `shareShifts` for chronological sorting ([review-board.tsx](../../apps/web/workspace/review-board.tsx)).
- Tolerate restricted browser storage on optional cross-tab notices ([settings-assistant.tsx](../../apps/web/workspace/settings-assistant.tsx)); note drafts follow [e-research-notebook-draft-storage.md](0077-research-notebook-draft-storage.md).
- After the terminal line, a [reading](../../apps/web/workspace/assistant/reading.ts) still listens for caller cancellation until the stream closes.

## Consequences

- Raising the minimum Safari floor retires these workarounds together without affecting unrelated ADRs.
