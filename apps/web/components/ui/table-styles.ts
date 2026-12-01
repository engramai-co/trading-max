export const tableVariantsClass = "tm-table-variants relative min-w-0 [container:record-table/inline-size]";
export const wrappingTableLinkClass = "whitespace-normal wrap-anywhere text-start";
export const wideTableClass = [
  "tm-table-wide phone-viewport:hidden [@container_record-table_(max-width:32rem)]:hidden",
  "print:[&.mx-holdings-active]:block",
].join(" ");

// Keep defaults weaker than individual table and cell styles.
export const tableReadingClass = [
  "[:where(&)]:[inline-size:100%] [:where(&_:is(th,td))]:align-middle [:where(&_:is(th,td))]:[border-block-end:1px_solid_var(--border)]",
  "[:where(&_th,&_td:not(.mx-month-table_.mx-month-return))]:[padding-inline:var(--tm-table-cell-inline)]",
  "[:where(&_th,&_td:not(.mx-month-table_.mx-month-return))]:[padding-block:var(--spacing-px-12)]",
  "[:where(&_td:not(.mx-month-table_.mx-month-return),&_th:not(.mx-month-table_thead_th:not(:first-child)))]:[text-align:var(--tm-table-cell-align,start)]",
  "[:where(&_thead_th)]:text-muted-foreground [:where(&_thead_th)]:whitespace-nowrap [:where(&_:is(thead,tbody)_th)]:font-medium",
  "[:where(&_thead_th)]:text-[length:var(--mx-text-label,0.75rem)]",
  "[:where(&_tbody:last-of-type_tr:last-child_:is(th,td))]:[border-block-end-color:transparent]",
  "[:where(&)_.mx-align-right]:text-end [:where(&)_.mx-align-right]:whitespace-nowrap",
  "[:where(&_tr[data-active])]:[--tm-table-row:var(--mx-soft)]",
  "[:where(&.mx-table_tbody_tr)]:hover:[--tm-table-row:var(--mx-soft)]",
  "[:where(&.mx-table_tbody_tr[data-state=selected])]:hover:bg-(--mx-soft)",
  "[:where(&_tr[data-state=selected])]:bg-selection",
  "data-[slot=table]:[:where(&_tr[data-state=selected])]:[--tm-table-row:var(--selection)]",
  "[:where(&_.mx-table-button)]:text-left [:where(&_.mx-table-button)]:[border:0] [:where(&_.mx-table-button)]:p-0 [:where(&_.mx-table-button)]:bg-transparent [:where(&_.mx-table-button)]:text-inherit [:where(&_.mx-table-button)]:flex [:where(&_.mx-table-button)]:items-center [:where(&_.mx-table-button)]:gap-mx-sm [:where(&_.mx-table-button)]:w-full",
  "[@media(hover:hover)]:[:where(&.mx-table_tbody_tr:hover)]:[background:var(--mx-soft)]",
  "[:where(&.mx-table_td_small)]:block [:where(&.mx-table_td_small)]:mt-[4px] [:where(&.mx-table_td_small)]:text-[12px] [:where(&.mx-table_td_small)]:text-muted-foreground",
  "[:where(&.mx-table_th_small)]:block [:where(&.mx-table_th_small)]:mt-[2px] [:where(&.mx-table_th_small)]:text-[11px] [:where(&.mx-table_th_small)]:font-normal [:where(&.mx-table_th_small)]:tracking-normal [:where(&.mx-table_th_small)]:text-(color:--mx-muted)",
  "phone-viewport:[:where(.mx-page_&.mx-table_:is(td,tbody_th))]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&.mx-table_:is(td,tbody_th))]:font-normal phone-viewport:[:where(.mx-page_&.mx-table_:is(td,tbody_th))]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_&.mx-table_thead_th)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&.mx-table_thead_th)]:font-medium phone-viewport:[:where(.mx-page_&.mx-table_thead_th)]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_&.mx-table_:is(th,td)_small)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&.mx-table_:is(th,td)_small)]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_.mx-desktop-holdings_&.mx-table_td)]:[padding-block:var(--mx-space-items)]",
  "phone-viewport:pointer-coarse:[:where(.mx-page_&.mx-table_tbody_a)]:relative",
  "phone-viewport:pointer-coarse:[:where(.mx-page_&.mx-table_tbody_a)]:after:absolute phone-viewport:pointer-coarse:[:where(.mx-page_&.mx-table_tbody_a)]:after:content-['']",
  "phone-viewport:pointer-coarse:[:where(.mx-page_&.mx-table_tbody_a)]:after:[inset:min(0px,calc(50%-22px))]",
].join(" ");

const pinnedFirstCell = [
  "[@media_not_print]:[:where(&[data-pin-first]_:is(thead>tr>th:first-child:not([colspan]),tbody>tr>th:first-child[scope=row],tfoot>tr>th:first-child[scope=row]:not([colspan])))]:sticky",
  "[:where(&[data-pin-first]_:is(thead>tr>th:first-child:not([colspan]),tbody>tr>th:first-child[scope=row],tfoot>tr>th:first-child[scope=row]:not([colspan])))]:start-0",
  "[:where(&[data-pin-first]_:is(thead>tr>th:first-child:not([colspan]),tbody>tr>th:first-child[scope=row],tfoot>tr>th:first-child[scope=row]:not([colspan])))]:z-1",
  "[:where(&[data-pin-first]_:is(thead>tr>th:first-child:not([colspan]),tbody>tr>th:first-child[scope=row],tfoot>tr>th:first-child[scope=row]:not([colspan])))]:bg-[var(--tm-table-row,var(--card))]",
].join(" ");

export const tableScrollStateClass = [
  pinnedFirstCell,
  "before:opacity-0 after:opacity-0 after:[inset-inline-start:calc(100%-var(--spacing-mx-xs))]",
  "data-more-start:before:opacity-100 data-more-end:after:opacity-100",
  "supports-[container-type:scroll-state]:[container:table-scrollport/scroll-state]",
  "supports-[container-type:scroll-state]:[@container_table-scrollport_scroll-state(scrollable:inline-start)]:before:opacity-100",
  "supports-[container-type:scroll-state]:[@container_table-scrollport_scroll-state(scrollable:inline-end)]:after:opacity-100",
  "print:[container-type:normal] print:[:where(&:not([data-sticky-header])_thead,&_th)]:static print:[:where(&:not([data-sticky-header])_thead,&_th)]:[translate:none]",
].join(" ");
export const tableModeProbeClass = [
  "tm-table-mode-probe absolute invisible size-px hidden",
  "phone-viewport:block [@container_record-table_(max-width:32rem)]:block",
].join(" ");
export const compactTableClass = [
  "tm-table-compact hidden print:[&.mx-holdings-active]:flex",
  "phone-viewport:[display:var(--tm-compact-layout,block)] [@container_record-table_(max-width:32rem)]:[display:var(--tm-compact-layout,block)]",
].join(" ");
export const compactHoldingsClass = "mx-mobile-holdings [--tm-compact-layout:flex] flex-col";
export const compactRecordsClass = [
  "mx-compact-records",
  "[&_:is(dl,dd)]:m-0 [&_:is(dl+dl,section+section)]:[border-top:1px_solid_var(--mx-border)]",
  "[&_:is(dl+dl,section+section)]:mt-px-12 [&_:is(dl+dl,section+section)]:pt-px-12",
  "[&_dl>div]:flex [&_dl>div]:items-baseline [&_dl>div]:justify-between [&_dl>div]:gap-px-12 [&_dl>div]:py-px-4",
  "[&_dt]:shrink [&_dt]:text-(color:--mx-muted)",
  "[&_dd]:[min-inline-size:0] [&_dd]:wrap-anywhere [&_dd]:text-end [&_dd]:tabular-nums",
  "[&_.mx-text-link]:whitespace-normal",
  compactTableClass,
].join(" ");
// Keep the native header in the horizontal scrollport as it follows page scroll.
export const stickyTableHeaderClass = [
  "data-sticky-header:[&_thead]:relative data-sticky-header:[&_thead]:z-(--z-sticky) data-sticky-header:[&_thead]:bg-card",
  "data-sticky-header:[&_thead]:[translate:0_clamp(0px,calc(var(--tm-table-page-offset,-100vh)+var(--shell-sticky-height,56px)+var(--tm-table-rail-height,0px)),var(--tm-table-header-travel,0px))]",
  // Document scroll padding already clears the shell's top bar.
  "data-sticky-header:[&_tbody_:is(button,a,input)]:[scroll-margin-block-start:calc(var(--tm-table-rail-height,0px)+var(--tm-table-header-size,0px))]",
  "print:data-sticky-header:[&_thead]:static print:data-sticky-header:[&_thead]:[translate:none]",
].join(" ");
