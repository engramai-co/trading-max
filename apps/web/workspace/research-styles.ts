import { cn } from "@/lib/utils";

export const researchPageClass = cn(
  "mx-research-page relative",
  "[&>.mx-page-heading]:items-center [&>.mx-page-heading]:pb-0 [&>.mx-page-heading_h1]:text-[28px]",
  "phone-viewport:[&>.mx-page-heading]:flex-col phone-viewport:[&>.mx-page-heading]:items-start phone-viewport:[&>.mx-page-heading]:gap-[var(--mx-space-heading)] phone-viewport:[&>.mx-page-heading_h1]:text-[25px]",
  "[&_.mx-page-actions]:flex-auto phone-viewport:[&_.mx-page-actions]:self-stretch",
);

export const financialTableClass = cn(
  "mx-financial-table [:where(&_:is(th,td))]:whitespace-nowrap [:where(&_:is(th,td):not(:first-child))]:[--tm-table-cell-align:end]",
  "[:where(&_th_small)]:mt-[4px] [:where(&_th_small)]:block [:where(&_th_small)]:text-[12px] [:where(&_th_small)]:font-normal",
  "[:where(&_button:not([data-slot=button]))]:cursor-pointer [:where(&_button:not([data-slot=button]):not(:hover))]:[color:inherit]",
  "[:where(&_button:not([data-slot=button]))]:[background:none] [:where(&_button:not([data-slot=button]))]:[border:0]",
  "[:where(&_button:not([data-slot=button]))]:px-0 [:where(&_button:not([data-slot=button]))]:py-[3px]",
  "[:where(&_button:not([data-slot=button]))]:[font:inherit] [:where(&_button:not([data-slot=button]))]:[text-align:inherit]",
  "[:where(&_button:not([data-slot=button]):hover)]:text-(color:--mx-brand) [:where(&_button:not([data-slot=button]):hover)]:underline",
  "[:where(&_td>button:not([data-slot=button]))]:relative [:where(&_td>button:not([data-slot=button]))]:after:absolute",
  "[:where(&_td>button:not([data-slot=button]))]:after:[inset:-10px_-8px] [:where(&_td>button:not([data-slot=button]))]:after:content-['']",
  "[:where(&_tr[data-active])]:bg-(--mx-soft) [:where(&_tfoot)]:font-semibold",
  "phone-viewport:[:where(&_:is(th,td))]:[--tm-table-cell-inline:var(--spacing-px-8)]",
  "phone-viewport:[:where(.mx-page_&_:is(td,tbody_th))]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&_:is(td,tbody_th))]:font-normal phone-viewport:[:where(.mx-page_&_:is(td,tbody_th))]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_&_thead_th)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&_thead_th)]:font-medium phone-viewport:[:where(.mx-page_&_thead_th)]:leading-[1.5]",
);

export const researchSourceListClass = cn(
  "grid list-none gap-[12px] p-0",
  "[:where(&_li)]:flex [:where(&_li)]:flex-wrap [:where(&_li)]:gap-x-[14px] [:where(&_li)]:gap-y-[7px] [:where(&_li)]:[border-bottom:1px_solid_var(--mx-border)]",
  "[:where(&_li)]:py-[12px] [:where(&_li)]:text-[12px] [:where(&_li)]:wrap-anywhere [:where(&_strong)]:w-full [:where(&_code)]:text-(color:--mx-muted)",
);

export const researchUnitClass = "text-[12px] text-(color:--mx-muted) tabular-nums phone-viewport:[.mx-page_&]:text-(length:--mx-text-label) phone-viewport:[.mx-page_&]:font-medium phone-viewport:[.mx-page_&]:leading-[1.5]";
export const researchSparkCellClass = "w-[1%] [padding-inline:16px_20px]";

export const researchActionsClass = "mx-research-actions ml-auto flex items-center gap-2";

export const securityAmountClass =
  "mx-security-amount inline-block max-w-full overflow-x-auto overflow-y-hidden text-start align-bottom whitespace-nowrap";

export const etfReadingClass = "inline-flex flex-wrap items-baseline gap-[4px] tabular-nums";
export const etfEvidenceClass = "mx-etf-evidence inline-flex flex-wrap items-baseline gap-x-[8px] gap-y-[4px] tabular-nums";

export const evidenceDotClass = "mx-evidence-dot inline-block size-[6px] shrink-0 rounded-full bg-warning";

export const documentFeedClass = cn(
  "mx-document-feed [&_article]:grid [&_article]:grid-cols-[92px_minmax(0,1fr)] [&_article]:gap-5 [&_article]:border-b [&_article]:border-b-border [&_article]:py-[18px] [&_article:last-child]:[border-bottom:0]",
  "[&_a]:font-[550] [&_a]:wrap-anywhere [&_time]:text-[12px] [&_time]:text-muted-foreground [&_time]:tabular-nums [&_span]:mt-1.5 [&_span]:block [&_span]:text-[12px]",
  "phone-viewport:text-(length:--mx-text-body) phone-viewport:font-normal phone-viewport:leading-[1.5]",
  "phone-viewport:[&_article]:grid-cols-1 phone-viewport:[&_article]:gap-1.5 phone-viewport:[&_a]:font-semibold",
  "phone-viewport:pointer-coarse:[&_a]:relative phone-viewport:pointer-coarse:[&_a]:after:absolute",
  "phone-viewport:pointer-coarse:[&_a]:after:[inset:min(0px,calc(50%-22px))] phone-viewport:pointer-coarse:[&_a]:after:content-['']",
);
export const rankingLinkClass = cn(
  "relative inline-flex cursor-pointer items-center gap-1 p-0 text-left no-underline [background:none] [border:0] [color:inherit] [font:inherit]",
  "[&:hover]:text-(color:--mx-brand) focus-visible:rounded-[3px] focus-visible:[outline:2px_solid_var(--mx-brand)] focus-visible:outline-offset-2",
  "after:absolute after:inset-x-[-6px] after:inset-y-[-12px] after:content-['']",
);

export const researchTechnicalDisclosureClass =
  "min-h-[40px] content-center rounded-[var(--radius-control)] focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-offset-2 focus-visible:outline-ring pointer-coarse:min-h-[44px]";

export const financialReadingClass = cn(
  "[--mx-reading-target:32px] [--mx-reading-row:calc(1lh+6px)]",
  "my-[min(0px,calc((var(--mx-reading-row)-var(--mx-reading-target))/2))] -mx-[8px] [border:0]! px-[8px]! py-[3px]! [font:inherit]!",
  "pointer-coarse:[--mx-reading-target:44px] print:m-0 print:inline-block! print:min-h-0! print:px-0!",
);
