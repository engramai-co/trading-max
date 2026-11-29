export const pickerChevronClass = [
  "tm-picker-chevron pointer-events-none flex-none text-muted-foreground",
  "[transition:transform_var(--motion-fast)] motion-reduce:transition-none",
  "[[data-popup-open]_&]:[transform:rotate(180deg)]",
].join(" ");

export const pickerPopupClass = [
  "tm-picker-popup flex flex-col [inline-size:var(--anchor-width)] [min-inline-size:min(8rem,var(--available-width,8rem))]",
  "overflow-hidden rounded-(--radius-select) data-intrinsic:[inline-size:calc(var(--anchor-width)+20px)]",
].join(" ");

export const pickerListClass = [
  "tm-picker-list [min-block-size:0] [max-block-size:min(19rem,var(--available-height,19rem))]",
  "overflow-auto overscroll-contain p-2 scroll-p-2 outline-none data-empty:hidden",
].join(" ");

export const pickerItemClass = [
  "tm-picker-item relative flex min-w-0 cursor-pointer items-center [min-block-size:36px] pointer-coarse:[min-block-size:44px]",
  "rounded-(--radius-menu-item) py-1.5 ps-3 pe-[34px] text-sm/[1.5] font-medium",
  "data-selected:bg-selection data-highlighted:bg-accent [&[data-selected][data-highlighted]]:bg-accent",
  "data-disabled:cursor-default data-disabled:opacity-50",
  "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:-outline-offset-2",
  "forced-colors:data-highlighted:[outline:2px_solid_Highlight] forced-colors:data-highlighted:-outline-offset-2",
].join(" ");

export const pickerCheckClass = "tm-picker-check absolute end-[12px] flex text-link";
export const pickerItemTextClass = "tm-picker-item-text min-w-0 wrap-anywhere";
export const pickerGroupLabelClass = "tm-picker-group-label px-3 py-2 text-xs/none leading-[inherit] text-muted-foreground";

export const pickerActionClass = [
  "inline-grid flex-none place-items-center [inline-size:28px] [min-block-size:28px] p-0 border-0",
  "rounded-(--radius-control) bg-transparent text-muted-foreground cursor-pointer",
  "[&:hover:not(:disabled)]:bg-accent [&:hover:not(:disabled)]:text-foreground",
  "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]",
].join(" ");

export const pickerChipClass = [
  "tm-picker-chip relative inline-flex items-center max-w-full min-w-0 [min-block-size:26px] px-2",
  "rounded-(--radius-control) bg-secondary text-foreground text-xs/[inherit] font-medium has-[.tm-picker-remove]:pe-0",
  "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]",
].join(" ");

export const pickerRemoveClass = [
  "tm-picker-remove [inline-size:24px] [min-block-size:26px]",
  "pointer-coarse:[inline-size:44px] pointer-coarse:[min-block-size:44px]",
].join(" ");

export const pickerChipLabelClass =
  "truncate pointer-coarse:[[data-reveal-labels]_&]:whitespace-normal pointer-coarse:[[data-reveal-labels]_&]:wrap-anywhere";
