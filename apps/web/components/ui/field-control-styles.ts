import { cva } from "class-variance-authority";

export const fieldFocusClass =
  "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]";

export const fieldControlVariants = cva([
  "tm-field-control box-border [min-block-size:2.5rem] rounded-(--radius-control) text-foreground [&::-webkit-search-cancel-button]:hidden",
  "border border-input bg-field text-sm/[1.5] px-[14px] [font-family:inherit]",
  "hover:[&:not(:disabled,[data-disabled],[aria-invalid=true])]:border-(--input-hover)",
  "aria-invalid:border-destructive aria-invalid:hover:border-destructive",
  "data-[slot=input-group]:has-[>[aria-invalid=true]]:border-destructive data-[slot=input-group]:has-[>[aria-invalid=true]]:hover:border-destructive",
  "placeholder:text-placeholder placeholder:opacity-100",
  "disabled:opacity-50 data-disabled:opacity-50",
  "[transition:border-color_var(--motion-fast)] motion-reduce:transition-none",
  "dark:scheme-dark [html[data-tm-color-scheme=light]_&]:scheme-light",
  "pointer-coarse:[min-block-size:2.75rem]",
  fieldFocusClass,
], {
  variants: {
    kind: {
      input: "pointer-coarse:text-[length:max(16px,1rem)]",
      textarea: "block resize-none rounded-(--radius-menu-item) py-[7px] pointer-coarse:text-[length:max(16px,1rem)]",
    },
  },
});
