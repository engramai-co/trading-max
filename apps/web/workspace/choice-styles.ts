export const choiceTrackClass = "relative isolate inline-flex items-center max-w-full bg-muted border border-transparent rounded-(--radius-control) p-[3px] pointer-coarse:[border-block:0] pointer-coarse:py-0";

export const choiceItemClass = [
  "relative z-1 [border:0] rounded-(--radius-control) bg-transparent",
  "shrink-0 min-h-[32px] min-w-[32px] px-[9px] py-[5px] pointer-coarse:min-h-[44px] pointer-coarse:min-w-[44px]",
  "text-muted-foreground [font-family:inherit] text-xs/[1.5] font-[550] whitespace-nowrap cursor-pointer",
  "[transition:color_var(--motion-fast),background-color_var(--motion-fast)]",
  "pointer-fine:before:absolute pointer-fine:before:inset-x-0 pointer-fine:before:-inset-y-[4px] pointer-fine:before:content-['']",
  "[&:is(:hover,:focus-visible,[aria-selected=true],[aria-pressed=true],[aria-checked=true])]:text-foreground",
  "[.mx-tabs:not([data-indicated])>_&:is([aria-selected=true]),.mx-segments:not([data-indicated])>_&:is([aria-pressed=true],[aria-checked=true])]:bg-(--segment-indicator)",
].join(" ");

export const segmentMarkerClass = "mx-segment-marker inline-block size-mx-xs mr-mx-xs rounded-[50%] bg-current align-[1px]";

export const selectionIndicatorClass = [
  "mx-indicator absolute inset-[0_auto_auto_0] origin-top-left rounded-(--radius-control) pointer-events-none invisible bg-(--segment-indicator)",
  "[[data-indicated]>_&]:visible forced-colors:hidden",
].join(" ");
