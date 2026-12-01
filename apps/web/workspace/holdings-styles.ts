import { rowValueClass } from "@/ui/workspace-primitives";
export const holdingFocusClass =
  "focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-offset-2 focus-visible:outline-ring forced-colors:focus-visible:outline-[Highlight]";

export const mobileHoldingClass = [
  "mx-holding-mobile block w-full border-0 border-b border-x-current border-t-current border-b-border bg-transparent px-0 py-[17px] text-left text-inherit last:border-b-0 last:border-b-current",
  "[.mx-page_&]:phone-viewport:py-(--mx-space-items) [.mx-page_&]:phone-viewport:text-(length:--mx-text-body) [.mx-page_&]:phone-viewport:font-normal [.mx-page_&]:phone-viewport:leading-[1.5]",
  "[&>div]:flex [&>div]:items-center [&>div]:justify-between [&>div]:gap-3",
  "[&>footer]:mt-3 [&>footer]:flex [&>footer]:flex-wrap [&>footer]:justify-between [&>footer]:gap-mx-sm [&>footer]:text-[12px] [&>footer]:text-muted-foreground",
  "[.mx-page_&>footer]:phone-viewport:mt-(--mx-space-group) [.mx-page_&>footer]:phone-viewport:gap-x-(--mx-space-group) [.mx-page_&>footer]:phone-viewport:gap-y-(--mx-space-tight)",
  "[.mx-page_&>footer]:phone-viewport:font-medium [.mx-page_&>footer]:phone-viewport:leading-[1.5]",
  "[&>footer>span]:[min-inline-size:0] [&>footer>span]:wrap-anywhere",
  holdingFocusClass,
].join(" ");

export const holdingRowValueClass =
  rowValueClass + " flex-none [max-inline-size:calc(100%-64px)] whitespace-normal wrap-anywhere";

export const holdingDetailNameClass =
  "[&_.mx-instrument-name]:block [&_.mx-instrument-name]:max-w-none [&_.mx-instrument-name]:whitespace-normal [&_.mx-instrument-name]:wrap-anywhere [&_.mx-instrument-name]:text-[13px] [&_.mx-instrument-name]:text-foreground";
