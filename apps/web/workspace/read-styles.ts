export const loadingShapeClass =
  "mx-loading-shape rounded-(--radius-tooltip) [min-height:inherit] [:where(&)]:bg-(--mx-placeholder) [.mx-plot-loading_&]:h-full";

export const dataBodyClass = "mx-data-body [transition:opacity_150ms_ease-out] aria-busy:opacity-[0.64] motion-reduce:[transition:none]";
export const freshnessGroupClass = "mx-freshness-group inline-flex flex-wrap items-center gap-mx-xs";

export const toolbarClass = "mx-toolbar [:where(&>*)]:max-w-full";
export const researchFilterClass = "mx-research-filter w-[183px] max-w-full";

export const threeMetricGridClass = "mx-metric-grid-three [:where(&)]:grid-cols-3 phone-viewport:[:where(&)]:grid-cols-[1fr]";

export const prerequisiteListClass = "mx-review-prerequisites m-0 mb-px-12 ps-[1.2em] list-disc [&_li+li]:[margin-block-start:var(--spacing-mx-xs)]";

export const detailsClass = [
  "mx-details [:where(&)]:text-[12px] [:where(&)]:leading-[1.7]",
  "[:where(&>summary)]:px-0 [@media_not_all_and_(pointer:coarse)]:[:where(&>summary)]:py-px-14",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&)]:font-normal phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
].join(" ");

export const chartDataClass = [
  "mx-chart-data [:where(&)]:mt-px-18 [:where(&)]:[border-top:1px_solid_var(--mx-border)] [:where(&)]:pt-px-12",
  "[:where(&>summary)]:cursor-pointer [:where(&>summary)]:min-h-[36px] [:where(&>summary)]:text-[12px]",
  "phone-viewport:[:where(.mx-page_&>summary)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&>summary)]:font-medium phone-viewport:[:where(.mx-page_&>summary)]:leading-[1.5]",
  "pointer-coarse:[:where(&>summary)]:min-h-[44px]",
].join(" ");

export const priceCaveatClass = "mx-price-caveat text-[12px] text-warning";

export const textLinkButtonClass = [
  "mx-text-link [:where(&)]:py-px-8 [:where(&)]:px-0 [:where(&)]:min-h-[40px] [:where(&)]:[border:0] [:where(&)]:[background:transparent] [:where(&)]:text-left",
  "phone-viewport:[:is(.mx-reading-sheet,.mx-digest,.mx-map-reading)_&:not(.mx-reading-source)]:min-h-[44px]",
].join(" ");

export const companyLogoClass = "mx-company-logo shrink-0 bg-(--mx-surface) [border:1px_solid_var(--mx-border)] [:where(&_img)]:object-contain [:where(&_img)]:p-px-7";

export const analystRatingClass = [
  "[--mx-rating-0:var(--muted-foreground)] [--mx-rating-1:var(--placeholder)] [--mx-rating-2:var(--input)]",
  "[--mx-rating-3:var(--switch-off)] [--mx-rating-4:var(--border-strong)]",
  "supports-[color:color-mix(in_oklab,red,blue)]:[--mx-rating-1:color-mix(in_oklab,var(--muted-foreground)_85%,var(--card))]",
  "supports-[color:color-mix(in_oklab,red,blue)]:[--mx-rating-2:color-mix(in_oklab,var(--muted-foreground)_70%,var(--card))]",
  "supports-[color:color-mix(in_oklab,red,blue)]:[--mx-rating-3:color-mix(in_oklab,var(--muted-foreground)_55%,var(--card))]",
  "supports-[color:color-mix(in_oklab,red,blue)]:[--mx-rating-4:color-mix(in_oklab,var(--muted-foreground)_40%,var(--card))]",
].join(" ");
export const analystRatingBarClass = "overflow-hidden supports-[overflow:clip]:overflow-clip";
