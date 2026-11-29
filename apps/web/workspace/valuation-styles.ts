export const valuationSummaryClass = [
  "[min-block-size:40px] cursor-pointer rounded-(--radius-control) [transition:color_var(--motion-fast)]",
  "pointer-coarse:[min-block-size:44px]",
  "focus-visible:outline-solid focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
  "forced-colors:focus-visible:outline-[Highlight]",
].join(" ");

export const draftStatusClass = "mx-draft-status mt-[4px] mb-mx-sm text-[12px] text-muted-foreground empty:m-0";

export const draftMarkClass = "before:me-[5px] before:inline-block before:size-[6px] before:rounded-[50%] before:bg-link before:align-middle";

export const contextFactsClass = [
  "grid grid-cols-2 gap-x-[28px] gap-y-[22px]",
  "[&>div]:block [&>div]:min-w-0 [&>div]:[border:0] [&>div]:p-0",
  "[&_dd]:mt-[8px] [&_dd]:text-left [&_dd]:text-[18px]",
  "phone-viewport:[&_dd]:text-(length:--mx-text-body)",
  "phone-viewport:[&_dd]:font-medium phone-viewport:[&_dd]:leading-[1.5]",
].join(" ");
