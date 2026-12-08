# UI component source

Shared shadcn/ui primitives for the web app (`apps/web/components/ui`).

- CLI: `shadcn@4.23.0` (pinned in [package.json](../../package.json))
- Style: `base-luma` ([components.json](../../components.json))
- Primitives: `@base-ui/react`; icons: `lucide-react`
- Tokens & CSS variables: `app/shadcn-theme.css` (`tailwind.cssVariables: true`, Palette A neutral zinc surfaces)

## Modules

- **Actions & links:** `button.tsx` (includes `CloseButton`, pill geometry, 40/44/32 sizes, 2px focus ring), `copy-button.tsx` (`command="--copy"` / `commandfor` with Safari 16.4 click fallback, Clipboard API + `execCommand` fallback, `role="status"`), `text-link.tsx`.
- **Forms & inputs:** `input.tsx`, `input-group.tsx`, `textarea.tsx`, `field.tsx`, `form-field.tsx`, `label.tsx`, `numeric-input.tsx`, `search-input.tsx`, `file-picker.tsx` (shared styles in `field-control-styles.ts`).
- **Selection & progress:** `checkbox.tsx`, `switch.tsx`, `tabs.tsx`, `toggle.tsx`, `toggle-group.tsx`, `radio-group.tsx`, `progress.tsx` (shared styles in `choice-styles.ts`).
- **Pickers:** `select.tsx`, `combobox.tsx`, `native-select.tsx` (shared styles in `picker-styles.ts`).
- **Overlays & command:** `dialog.tsx`, `alert-dialog.tsx`, `sheet.tsx`, `drawer.tsx`, `popover.tsx`, `dropdown-menu.tsx`, `tooltip.tsx`, `hover-card.tsx`, `command.tsx` (shared styles in `overlay-styles.ts`; workspace overlay composition in `workspace/overlay.tsx`).
- **Data & feedback:** `collapsible.tsx`, `disclosure.tsx`, `table.tsx` (styles in `table-styles.ts`), `card.tsx`, `badge.tsx`, `alert.tsx`, `avatar.tsx`, `empty.tsx`, `pagination.tsx`, `skeleton.tsx`, `spinner.tsx`, `toast.tsx`.

## Assistant UI

MaxAI uses `@assistant-ui/react@0.15.38` and `@assistant-ui/react-ai-sdk@1.4.25` (pinned exact) wrapping the Pydantic AI streaming transport, with the same `base-luma` `Button`, `Sheet` and `AlertDialog` primitives.

Progress and step primitives live in [`apps/web/components/ai-elements`](../ai-elements/) (`loader.tsx`, `shimmer.tsx`, `chain-of-thought.tsx`). They adapt only `Loader`, `Shimmer`, and `ChainOfThoughtStep` from [Vercel AI Elements](https://github.com/vercel/ai-elements/tree/6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12) (commit `6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12`, Apache License 2.0, Copyright 2023 Vercel, Inc.; attribution and rewrite scope recorded in [`THIRD_PARTY_NOTICES.md`](../../../../THIRD_PARTY_NOTICES.md)). Unused collapsible wrappers, Radix UI dependencies, and `motion` are omitted; finished work steps stay on native `Disclosure`, and `Shimmer` renders static text with a clipped `transform`-only highlight layer in `app/shadcn-theme.css`.
