import { cn } from "@/lib/utils";

export const researchPageClass = cn(
  "mx-research-page",
  "[&>.mx-page-heading]:items-center [&>.mx-page-heading]:pb-0 [&>.mx-page-heading_h1]:text-[28px]",
  "phone-viewport:[&>.mx-page-heading]:flex-col phone-viewport:[&>.mx-page-heading]:items-start phone-viewport:[&>.mx-page-heading]:gap-[var(--mx-space-heading)] phone-viewport:[&>.mx-page-heading_h1]:text-[25px]",
  "[&_.mx-page-actions]:flex-auto phone-viewport:[&_.mx-page-actions]:self-stretch",
);

export const researchActionsClass = "mx-research-actions ml-auto flex items-center gap-2";

export const securityAmountClass =
  "mx-security-amount inline-block max-w-full overflow-x-auto overflow-y-hidden text-start align-bottom whitespace-nowrap";

export const documentFeedClass = cn(
  "mx-document-feed [&_article]:grid [&_article]:grid-cols-[92px_minmax(0,1fr)] [&_article]:gap-5 [&_article]:border-b [&_article]:border-b-border [&_article]:py-[18px] [&_article:last-child]:[border-bottom:0]",
  "[&_a]:font-[550] [&_a]:wrap-anywhere [&_time]:text-[12px] [&_time]:text-muted-foreground [&_time]:tabular-nums [&_span]:mt-1.5 [&_span]:block [&_span]:text-[12px]",
  "phone-viewport:[&_article]:grid-cols-1 phone-viewport:[&_article]:gap-1.5 phone-viewport:[&_a]:font-semibold",
);
export const rankingLinkClass =
  "mx-ranking-link relative inline-flex items-center gap-1 no-underline after:absolute after:inset-x-[-6px] after:inset-y-[-12px] after:content-['']";

export const researchTechnicalDisclosureClass =
  "min-h-[40px] content-center rounded-[var(--radius-control)] focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-offset-2 focus-visible:outline-ring pointer-coarse:min-h-[44px]";

export const financialReadingClass = cn(
  "mx-financial-reading [--mx-reading-target:32px] [--mx-reading-row:calc(1lh+6px)]",
  "my-[min(0px,calc((var(--mx-reading-row)-var(--mx-reading-target))/2))] -mx-[8px] [border:0]! px-[8px]! py-[3px]! [font:inherit]!",
  "pointer-coarse:[--mx-reading-target:44px] print:m-0 print:px-0!",
);
