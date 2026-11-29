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
