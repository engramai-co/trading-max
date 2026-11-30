export const tableVariantsClass = "tm-table-variants relative min-w-0 [container:record-table/inline-size]";
export const wideTableClass = [
  "tm-table-wide phone-viewport:hidden [@container_record-table_(max-width:32rem)]:hidden",
  "print:[&.mx-holdings-active]:block",
].join(" ");
export const tableModeProbeClass = [
  "tm-table-mode-probe absolute invisible size-px hidden",
  "phone-viewport:block [@container_record-table_(max-width:32rem)]:block",
].join(" ");
export const compactTableClass = [
  "tm-table-compact hidden print:[&.mx-holdings-active]:flex",
  "phone-viewport:[display:var(--tm-compact-layout,block)] [@container_record-table_(max-width:32rem)]:[display:var(--tm-compact-layout,block)]",
].join(" ");
// Keep the native header in the horizontal scrollport as it follows page scroll.
export const stickyTableHeaderClass = [
  "data-sticky-header:[&_thead]:relative data-sticky-header:[&_thead]:z-(--z-sticky) data-sticky-header:[&_thead]:bg-card",
  "data-sticky-header:[&_thead]:[translate:0_clamp(0px,calc(var(--tm-table-page-offset,-100vh)+var(--shell-sticky-height,56px)+var(--tm-table-rail-height,0px)),var(--tm-table-header-travel,0px))]",
  // Document scroll padding already clears the shell's top bar.
  "data-sticky-header:[&_tbody_:is(button,a,input)]:[scroll-margin-block-start:calc(var(--tm-table-rail-height,0px)+var(--tm-table-header-size,0px))]",
  "print:data-sticky-header:[&_thead]:static print:data-sticky-header:[&_thead]:[translate:none]",
].join(" ");
