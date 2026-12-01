// Zero-specificity defaults let surface utilities refine the shared primitives.
export const panelClass = [
  "mx-panel [:where(&)]:bg-card [:where(&)]:[border:1px_solid_var(--panel-edge)] [:where(&)]:rounded-(--radius-panel)",
  "[:where(&)]:p-[23px] [:where(&)]:[box-shadow:var(--shadow-panel)] [:where(&)]:min-w-0",
  "[@media(min-width:1600px)]:[:where(&)]:p-[28px] compact-viewport:[:where(&)]:p-[20px]",
  "phone-viewport:[:where(&)]:p-[18px] phone-viewport:[:where(&)]:rounded-[10px]",
  "phone-viewport:[:where(.mx-page_&:not(.mx-bento,.mx-overview-portfolio))]:p-(--mx-space-panel)",
  "phone-viewport:[:where(.mx-page_&)]:[box-shadow:none]",
].join(" ");

export const gridClass = [
  "mx-grid [:where(&)]:grid [:where(&)]:grid-cols-2 [:where(&)]:gap-[22px] [:where(&)]:[align-items:start]",
  "phone-viewport:[:where(&)]:grid-cols-1 phone-viewport:[:where(&)]:gap-(--mx-space-section)",
].join(" ");

export const metricGridClass = [
  "mx-metric-grid [:where(&)]:grid [:where(&:not(.mx-metric-grid-three))]:grid-cols-4 [:where(&)]:gap-[22px]",
  "tablet-viewport:[:where(&:not(.mx-metric-grid-three))]:grid-cols-2 phone-viewport:[:where(&)]:gap-[18px]",
  "phone-viewport:[:where(.mx-page_&:not(.mx-overview-statistics))]:gap-(--mx-space-items)",
  "[@media(max-width:359px)]:[:where(&:not(.mx-metric-grid-three))]:grid-cols-1",
].join(" ");

export const numberClass = [
  "mx-number [:where(&)]:mt-[7px] [:where(&)]:text-[clamp(1.3125rem,2vw,1.8125rem)] [:where(&)]:font-[550] [:where(&)]:tracking-[-0.9px] [:where(&)]:leading-[1.4]",
  "not-phone-viewport:[:where(.mx-metric-large_&:not(.mx-metric-grid.mx-metric-lead>.mx-metric:not(:first-child)_*))]:text-[clamp(2.375rem,4.6vw,3.75rem)] [:where(.mx-metric-large_&:not(.mx-metric-grid.mx-metric-lead>.mx-metric:not(:first-child)_*))]:tracking-[-2.3px] [:where(.mx-metric-large_&)]:leading-[1.17]",
  "phone-viewport:[:where(&)]:text-[25px] phone-viewport:[:where(&)]:font-semibold",
  "phone-viewport:[:where(.mx-metric-large_&:not(.mx-metric-grid.mx-metric-lead>.mx-metric:not(:first-child)_*))]:text-[46px]",
  "[:where(.mx-metric-grid.mx-metric-lead>.mx-metric:not(:first-child)_&)]:text-[clamp(18px,1.6vw,23px)]",
  "[:where(.mx-metric-grid.mx-metric-lead>.mx-metric:not(:first-child)_&)]:tracking-[-0.5px]",
  "phone-viewport:[:where(.mx-page_.mx-metric_&)]:mt-(--mx-space-tight) phone-viewport:[:where(.mx-page_.mx-metric_&)]:font-semibold",
  "phone-viewport:[:where(.mx-page_.mx-metric_&)]:text-(length:--mx-text-metric) phone-viewport:[:where(.mx-page_.mx-metric_&)]:leading-[1.25] phone-viewport:[:where(.mx-page_.mx-metric_&)]:tracking-[-0.02em]",
  "phone-viewport:[:where(.mx-page_.mx-metric-grid.mx-metric-lead>.mx-metric:first-child:not(.mx-metric-large)_&)]:text-(length:--mx-text-page)",
  "phone-viewport:[:where(.mx-page_.mx-metric-grid.mx-metric-lead>.mx-metric:first-child:not(.mx-metric-large)_&)]:tracking-[-0.025em]",
  "phone-viewport:[:where(.mx-page_.mx-metric-grid.mx-metric-lead>.mx-metric-large:first-child_&)]:text-(length:--mx-text-lead)",
  "phone-viewport:[:where(.mx-page_.mx-metric-grid.mx-metric-lead>.mx-metric-large:first-child_&)]:leading-[1.12] phone-viewport:[:where(.mx-page_.mx-metric-grid.mx-metric-lead>.mx-metric-large:first-child_&)]:tracking-[-0.035em]",
  "phone-viewport:[:where(.mx-page_.mx-money-summary_.mx-metric-large_&)]:text-[min(var(--mx-text-lead),calc((100vw-64px)/7.2))] phone-viewport:[:where(.mx-page_.mx-money-summary_.mx-metric-large_&)]:leading-[1.12] phone-viewport:[:where(.mx-page_.mx-money-summary_.mx-metric-large_&)]:tracking-[-0.035em]",
].join(" ");

export const freshnessClass = [
  "mx-freshness [:where(&)]:inline-flex [:where(&)]:items-center [:where(&)]:gap-[7px] [:where(&)]:flex-wrap",
  "[:where(&)]:text-[0.75rem] [:where(&)]:text-(color:--mx-muted) [:where(&)]:leading-[1.7]",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&)]:font-medium phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
].join(" ");

export const statusDotClass = "mx-status-dot [:where(&)]:size-[5px] [:where(&)]:rounded-[50%] [:where(&)]:bg-current [:where(&)]:shrink-0";

export const textLinkClass = [
  "mx-text-link [:where(&)]:inline-flex [:where(&)]:items-center [:where(&)]:gap-[7px] [:where(&)]:text-(color:--mx-brand) [:where(&)]:text-[0.75rem] [:where(&)]:font-semibold [:where(&)]:no-underline",
  "[:where(&:is(button))]:py-px-8 [:where(&:is(button))]:px-0 [:where(&:is(button))]:min-h-[40px] [:where(&:is(button))]:[border:0] [:where(&:is(button))]:[background:transparent] [:where(&:is(button))]:text-left",
  "phone-viewport:[:is(.mx-reading-sheet,.mx-digest,.mx-map-reading)_&:is(button):not(.mx-reading-source)]:min-h-[44px]",
  "[:where(&:not(button))]:min-h-[32px] pointer-coarse:[:where(&:not(button))]:min-h-[44px]",
  "[:where(&:not(.mx-compact-records_*,.tm-constituent-table_th:first-child_*,.tm-allocation-table_:is(th,td):first-child_*))]:whitespace-nowrap",
  "[:where(&[data-slot=text-link]:not(:is(td,th)_*))]:[min-block-size:var(--mx-action-size)]",
  "[@media(hover:hover)]:[:where(&:hover)]:underline",
].join(" ");

export const toolbarClass = [
  "mx-toolbar [:where(&)]:flex [:where(&)]:justify-between [:where(&)]:items-center [:where(&)]:gap-[14px] [:where(&)]:flex-wrap [:where(&>*)]:max-w-full",
  "phone-viewport:[:where(&)]:items-stretch",
  "phone-viewport:[:where(.mx-page_&)]:[gap:var(--mx-space-group)_var(--mx-space-items)]",
].join(" ");

const instrumentStyles = [
  "[:where(&.mx-instrument,&_.mx-instrument)]:flex [:where(&.mx-instrument,&_.mx-instrument)]:items-center [:where(&.mx-instrument,&_.mx-instrument)]:gap-[12px] [:where(&.mx-instrument,&_.mx-instrument)]:min-w-0",
  "[:where(&.mx-instrument-small,&_.mx-instrument-small)]:gap-[9px] [:where(&.mx-instrument>span:last-child,&_.mx-instrument>span:last-child)]:min-w-0",
  "[:where(&.mx-instrument_strong,&_.mx-instrument_strong)]:block [:where(&.mx-instrument_strong,&_.mx-instrument_strong)]:wrap-anywhere [:where(&.mx-instrument_strong,&_.mx-instrument_strong)]:text-[0.75rem] [:where(&.mx-instrument_strong,&_.mx-instrument_strong)]:leading-[1.6] [:where(&.mx-instrument_strong,&_.mx-instrument_strong)]:font-[650]",
  "phone-viewport:[:where(&.mx-instrument_strong,&_.mx-instrument_strong)]:font-semibold",
].join(" ");

const monogramStyles = [
  "[:where(&.mx-monogram,&_.mx-monogram)]:grid [:where(&.mx-monogram,&_.mx-monogram)]:place-items-center [:where(&.mx-monogram,&_.mx-monogram)]:size-[40px] [:where(&.mx-monogram,&_.mx-monogram)]:shrink-0 [:where(&.mx-monogram,&_.mx-monogram)]:overflow-hidden",
  "[:where(&.mx-monogram:not(.mx-company-logo),&_.mx-monogram:not(.mx-company-logo))]:bg-(--mx-soft) [:where(&.mx-monogram,&_.mx-monogram)]:[border:1px_solid_var(--mx-border)] [:where(&.mx-monogram,&_.mx-monogram)]:rounded-(--radius-tooltip)",
  "[:where(&.mx-monogram,&_.mx-monogram)]:text-[0.75rem] [:where(&.mx-monogram,&_.mx-monogram)]:font-[650] [:where(&.mx-monogram,&_.mx-monogram)]:tracking-[-0.5px] [:where(&.mx-monogram,&_.mx-monogram)]:text-(color:--mx-ink)",
  "[:where(.mx-instrument-small_&.mx-monogram,&_.mx-instrument-small_.mx-monogram)]:size-[32px] phone-viewport:[:where(&.mx-monogram,&_.mx-monogram)]:font-semibold",
  "[:where(&.mx-monogram_img,&_.mx-monogram_img)]:size-full [:where(&.mx-monogram_img,&_.mx-monogram_img)]:object-contain [:where(&.mx-monogram:not(.mx-company-logo)_img,&_.mx-monogram:not(.mx-company-logo)_img)]:p-[5px] [:where(&.mx-monogram_img,&_.mx-monogram_img)]:bg-(--mx-surface)",
].join(" ");

const instrumentNameStyles = [
  "[:where(&.mx-instrument-name,&_.mx-instrument-name)]:block [:where(&.mx-instrument-name,&_.mx-instrument-name)]:text-[0.75rem] [:where(&.mx-instrument-name,&_.mx-instrument-name)]:leading-[1.6]",
  "[:where(&.mx-instrument-name,&_.mx-instrument-name)]:text-(color:--mx-muted) [:where(&.mx-instrument-name,&_.mx-instrument-name)]:truncate [:where(&.mx-instrument-name,&_.mx-instrument-name)]:max-w-[230px]",
].join(" ");

// Dense company views can apply the same styles once to their table or list.
export const companyInstrumentScopeClass = [instrumentStyles, monogramStyles, instrumentNameStyles].join(" ");
export const instrumentClass = "mx-instrument " + instrumentStyles;
export const monogramClass = "mx-monogram " + monogramStyles;
export const instrumentNameClass = "mx-instrument-name " + instrumentNameStyles;

export const rowLinkClass = [
  "mx-row-link [:where(&)]:flex [:where(&)]:items-center [:where(&)]:justify-between [:where(&)]:gap-mx-md [:where(&)]:min-h-[76px]",
  "[:where(&)]:py-[14px] [:where(&)]:[padding-inline:0] [:where(&)]:text-inherit [:where(&)]:no-underline",
  "[:where(&:not(:last-child))]:[border-bottom:1px_solid_var(--mx-border)]",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&)]:font-normal phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_&)]:[gap:var(--mx-space-group)_var(--mx-space-items)]",
  "[@media(hover:hover)]:[:where(&:hover_.mx-instrument_strong)]:text-(color:--mx-brand)",
].join(" ");

export const rowValueClass = [
  "mx-row-value [:where(&)]:text-right [:where(&)]:text-[13px] [:where(&)]:font-semibold [:where(&)]:whitespace-nowrap",
  "[:where(&_small)]:block [:where(&_small)]:text-[12px] [:where(&_small)]:font-medium [:where(&_small)]:text-(color:--mx-muted) [:where(&_small)]:mt-[4px]",
].join(" ");

export const chartFooterClass = [
  "mx-chart-footer [:where(&)]:[border-top:1px_solid_var(--mx-border)] [:where(&)]:pt-[15px] [:where(&)]:mt-mx-sm",
  "[:where(&)]:flex [:where(&)]:justify-between [:where(&)]:gap-[12px] [:where(&)]:flex-wrap [:where(&)]:text-[12px] [:where(&)]:text-(color:--mx-muted) [:where(&)]:leading-[1.7]",
].join(" ");

export const chartMetricsClass = [
  "mx-chart-metrics [:where(&)]:mb-[27px]",
  "phone-viewport:[:where(.mx-page_&)]:mb-(--mx-space-heading) phone-viewport:[:where(.mx-page_&)]:flex phone-viewport:[:where(.mx-page_&)]:flex-wrap",
  "phone-viewport:[:where(.mx-page_&>.mx-metric)]:flex-[1_1_34%] phone-viewport:[:where(.mx-page_&>.mx-metric:has(.mx-tag-help))]:basis-full",
  "[@media(max-width:359px)]:[:where(.mx-page_&>.mx-metric)]:basis-full",
].join(" ");

export const formHelpClass = [
  "mx-form-help [:where(&)]:text-[12px] [:where(&)]:text-(color:--mx-muted) [:where(&)]:leading-[1.9]",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&)]:font-normal phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
].join(" ");

export const proseClass = [
  "mx-prose [:where(&)]:text-[12px] [:where(&)]:leading-[1.95] [:where(&)]:text-(color:--mx-muted)",
  "[:where(&_ul)]:[list-style:revert] [:where(&_ul)]:[margin-block:revert] [:where(&_ul)]:[padding-inline-start:revert]",
  "[:where(&_li+li)]:mt-[9px] [:where(&_h3)]:text-(color:--mx-ink) [:where(&_h3)]:[margin:18px_0_8px] [:where(&_h3)]:text-[13px]",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&)]:font-normal phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
].join(" ");

export const periodControlClass = [
  "mx-period-control [:where(&)]:flex [:where(&)]:items-center [:where(&)]:flex-wrap [:where(&)]:justify-end [:where(&)]:[gap:8px_14px]",
  "phone-viewport:pointer-coarse:[:where(&)]:w-full",
  "phone-viewport:[:where(.mx-page_&)]:[gap:var(--mx-space-group)_var(--mx-space-items)]",
  "desktop-aux-compact:[:where(&)]:justify-start",
].join(" ");

export const periodSpanClass = [
  "mx-period-span [:where(&)]:text-(color:--mx-muted) [:where(&)]:text-[12px] [:where(&)]:tabular-nums [:where(&)]:whitespace-nowrap",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&)]:font-medium phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
].join(" ");
