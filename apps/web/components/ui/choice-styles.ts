export const choiceLabelClass = [
  "tm-choice-label inline-flex items-center gap-2 text-sm/[1.5] wrap-anywhere cursor-pointer",
  "[--tm-choice-target:40px] pointer-coarse:[--tm-choice-target:44px]",
  "min-h-(--tm-choice-target) min-w-[min(var(--tm-choice-target),100%)]",
  "data-disabled:opacity-50 data-disabled:cursor-not-allowed",
].join(" ");

export const choiceButtonClass = [
  "relative flex-none inline-grid items-center p-0 cursor-inherit",
  "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]",
].join(" ");
