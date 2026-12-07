# ADR-0091: Workspace Keyboard Shortcuts, LIFO Escape Layers, and Focus

## Status

Accepted

## Context

Nested drawers, pickers, and responsive segment menus must satisfy WCAG 2.1.4, 2.4.11, and 2.5.3 without OS shortcut collisions, dismissing stacked overlays together on one `Escape`, or losing focus when async headings replace.

## Decision

- Bind `Segments` switching to `Alt`/`Option`+1–9 (skipping inputs/dialogs per WCAG 2.1.4), expose visible short phone labels as accessible names (WCAG 2.5.3), and keep shortcuts active inside responsive menus ([foundation.tsx](../../apps/web/workspace/foundation.tsx), [shortcut-platform.ts](../../apps/web/workspace/shortcut-platform.ts)).
- Dispatch `Escape` via one capture-phase LIFO `escapeLayers` listener so only the topmost overlay closes and focus returns to its trigger ([foundation.tsx](../../apps/web/workspace/foundation.tsx)).
- Pre-mount live regions (`StatusMessage`, `ReadStatus`) so first transitions announce, keep `useCopy` reference-stable per locale, and apply focus-not-obscured scroll clearance (WCAG 2.4.11) ([shell.tsx](../../apps/web/workspace/shell.tsx)).
- Follow async research section heading replacements only while focus stayed on the prior heading, honouring `history.state.focusResearchSection === false` for in-page filters ([research-reading.tsx](../../apps/web/workspace/research-reading.tsx)).
- Keep `WorkspacePersistentSheet` as one mounted subtree (retaining `webpackFetchPriority: "low"` and `set-state-in-effect` to commit closed before Base UI animates open), return `SelectPicker` focus in a microtask, and guard document-wide `historyUndo` in `SearchPicker` ([overlay.tsx](../../apps/web/workspace/overlay.tsx), [picker.tsx](../../apps/web/workspace/picker.tsx)).

## Consequences

- New modals and popovers must register with `escapeLayers` instead of adding independent document `keydown` listeners.
