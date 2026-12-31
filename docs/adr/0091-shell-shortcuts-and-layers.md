# ADR-0091: Workspace Keyboard Shortcuts, LIFO Escape Layers, and Focus

## Status

Accepted

## Context

Nested drawers, pickers, and responsive segment menus must satisfy WCAG 2.1.4, 2.4.11, and 2.5.3 without OS shortcut collisions, dismissing stacked overlays together on one `Escape`, or losing focus when async headings replace.

## Decision

- [Workspace search](../../apps/web/workspace/shell.tsx) accepts Ctrl+K or Command+K alone. Ignore extra modifiers, consumed key events and IME composition so other commands leave the search dialog undisturbed.
- [Segments](../../apps/web/workspace/foundation.tsx) can opt into [Option+1–9 on Apple devices and Alt+1–9 on Windows](../../apps/web/workspace/shortcut-platform.ts). Ignore editable targets, open dialogs, key repeats and IME composition. Keep shortcuts active in responsive menus and expose visible short phone labels as accessible names.
- The [market map](../../apps/web/workspace/global-markets.tsx) and [decision timeline](../../apps/web/workspace/review-decisions.tsx) register with `useEscapeLayer`. Its capture listener dismisses the most recently registered layer within the focused menu or dialog, or the latest layer overall outside those containers. The map returns focus to its trigger if focus was in the popover. [Plot](0073-plot-gestures-docking-and-a11y.md) handles its own readings.
- [Workspace dialogs, alerts and sheets](../../apps/web/workspace/overlay.tsx) use Base UI dismissal and initial/final focus. The shared handler respects blocked dismissal, consumed keyboard events and IME composition. A nested list closes first and leaves focus in the picker. A second `Escape` closes the containing dialog or sheet ([overlay tests](../../apps/web/e2e/overlay-behaviour.spec.ts)).
- While a lazy `WorkspaceDrawer` loads, temporary listeners cancel the pending open on `Escape` outside IME composition, outside activation or navigation. With `animateInitialOpen`, the loaded drawer mounts closed and opens in a layout effect ([ADR-0134](0134-directive-rationale.md)).
- The [MaxAI panel](../../apps/web/workspace/assistant/shell.tsx) keeps one `WorkspacePersistentSheet` subtree mounted across layouts. Non-modal `Escape` requires focus inside. On close, return focus to the opener or MaxAI trigger unless following a citation or focus has already moved outside.
- Pre-mount live regions (`StatusMessage`, `ReadStatus`) so first transitions announce, keep `useCopy` reference-stable per locale, and apply focus-not-obscured scroll clearance (WCAG 2.4.11) ([shell.tsx](../../apps/web/workspace/shell.tsx)).
- Follow a replacement [research heading](../../apps/web/workspace/research-reading.tsx) only if the old heading still has focus or its removal left focus on the document body. Honour `history.state.focusResearchSection === false` for in-page filters.
- On an item press with `onSelect`, [SelectPicker](../../apps/web/workspace/picker.tsx) refocuses its trigger in a microtask before invoking the callback. `SearchPicker` guards against undo and redo events replayed while another field has focus.

## Consequences

- Close one layer per `Escape`. Keep focus in the remaining layer or restore it to the invoking control unless navigation has taken focus elsewhere.
