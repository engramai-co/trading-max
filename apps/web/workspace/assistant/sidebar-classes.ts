export const assistantThreadClass = "mx-assistant-thread relative flex min-h-0 flex-1 flex-col [&[hidden]]:hidden";
export const assistantHeadingClass = [
  "mx-assistant-heading flex min-h-[60px] flex-none items-center justify-between py-2 pr-3 pl-(--assistant-inline)",
  "[&_strong]:flex [&_strong]:items-center [&_strong]:gap-2 [&_strong]:text-[16px]/[inherit] [&_strong]:font-semibold",
  "dock-viewport:relative dock-viewport:[padding-block-start:16px] dock-viewport:before:absolute dock-viewport:before:content-['']",
  "dock-viewport:before:[inset-block-start:6px] dock-viewport:before:start-[calc(50%-16px)]",
  "dock-viewport:before:h-[4px] dock-viewport:before:w-[32px] dock-viewport:before:rounded-(--radius-control) dock-viewport:before:bg-border-strong",
].join(" ");
export const assistantSparkClass = "mx-assistant-spark text-muted-foreground";
export const assistantTranscriptClass = [
  "[@supports_not_(scrollbar-color:auto)]:[&::-webkit-scrollbar]:w-[8px]",
  "[@supports_not_(scrollbar-color:auto)]:[&::-webkit-scrollbar-thumb]:bg-(--scrollbar-thumb) [@supports_not_(scrollbar-color:auto)]:[&::-webkit-scrollbar-thumb]:rounded-(--radius-control)",
  "[@supports_not_(scrollbar-color:auto)]:[&::-webkit-scrollbar-track]:bg-(--scrollbar-track)",
  "mx-assistant-transcript min-h-0 flex-1 overflow-auto overscroll-contain wrap-anywhere",
  "pt-[11px] pr-[17px] pb-5 pl-(--assistant-inline) [overflow-anchor:none]",
  "[scrollbar-width:thin] [scrollbar-color:var(--scrollbar-thumb)_var(--scrollbar-track)] focus-visible:-outline-offset-2! [&_p]:m-0",
].join(" ");
export const assistantStepListClass = [
  "mx-assistant-step-list my-2 grid list-none gap-mx-xs py-0 pr-0 pl-1",
  "[&_li]:flex [&_li]:items-center [&_li]:justify-between [&_li]:gap-2",
  "[&_li>svg]:flex-none",
  "[&_small]:block [&_small]:text-[0.75rem]/[inherit] [&_small]:text-muted-foreground",
].join(" ");
export const assistantStepStatusClass = "mx-assistant-step-status shrink-0 text-[0.75rem]/[inherit]";
export const assistantStatusClass = "mx-assistant-status flex min-h-6 items-center gap-2 rounded-md text-[0.8125rem]/[1.25rem] text-muted-foreground";
export const assistantAnswerClass = "mx-assistant-answer";
export const assistantTurnStatusClass = "mx-assistant-turn-status text-[0.8125rem]/[inherit] text-muted-foreground";
export const assistantTurnBodyClass = "mx-assistant-turn-body flow-root";
