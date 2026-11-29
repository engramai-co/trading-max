export const modalLayerClass = "tm-modal-layer relative z-(--z-dialog) has-[>.mx-assistant-panel[role=complementary]]:z-(--z-sidebar)";

const overlayFadeClass = "data-starting-style:opacity-0 data-ending-style:opacity-0 data-ending-style:pointer-events-none";
const overlayMotionClass = [
  "[transition:opacity_var(--motion-slow),transform_var(--motion-slow)]",
  "data-ending-style:[transition:opacity_var(--motion-exit),transform_var(--motion-exit)]",
  "motion-reduce:[transition:opacity_var(--motion-exit)] motion-reduce:data-ending-style:[transition:opacity_var(--motion-exit)]",
].join(" ");

export const backdropClass = [
  "tm-overlay-backdrop fixed inset-0 z-(--z-overlay) bg-[var(--overlay-scrim)]",
  "[&:not(.mx-assistant-backdrop)]:[-webkit-backdrop-filter:blur(var(--overlay-blur))] [&:not(.mx-assistant-backdrop)]:[backdrop-filter:blur(var(--overlay-blur))]",
  "[transition:opacity_var(--motion-slow)] data-ending-style:[transition:opacity_var(--motion-exit)] motion-reduce:[transition:opacity_var(--motion-exit)]",
  overlayFadeClass,
].join(" ");

export const modalSurfaceClass = [
  "tm-overlay-surface fixed z-(--z-dialog) flex min-w-0 flex-col text-popover-foreground bg-popover",
  "border-panel-edge outline-none",
  "[html[data-tm-color-scheme=light]_&]:border-transparent [html[data-tm-color-scheme=light]_&]:shadow-(--shadow-dialog)",
  "forced-colors:[html[data-tm-color-scheme]_&]:border-[CanvasText] forced-colors:[html[data-tm-color-scheme=light]_&]:border-[CanvasText]",
  "pointer-coarse:[&_:is(input:not([type=checkbox],[type=radio]),textarea,select)]:[font-size:max(1rem,16px)]",
  overlayFadeClass,
  overlayMotionClass,
].join(" ");

export const dialogSurfaceClass = [
  "tm-overlay-dialog [--tm-overlay-padding:16px]",
].join(" ");

export const floatingPositionClass = "tm-floating-position z-(--z-popover) has-[>.tm-tooltip]:z-(--z-tooltip)";

export const floatingSurfaceClass = [
  "tm-floating-surface overflow-auto overscroll-contain rounded-(--radius-popover) bg-popover text-popover-foreground shadow-(--shadow-popover)",
  "[border:var(--mx-overlay-edge)]",
  // Surfaces with their own size limits keep control of that axis.
  "[&:where(:not(.tm-tooltip,.mx-help-popover,.mx-citation-preview,.mx-more-menu,.mx-appearance-menu))]:[max-inline-size:var(--available-width,calc(100vw-24px))]",
  "[&:where(:not(.mx-assistant-holdings-popover,.mx-more-menu,.mx-appearance-menu))]:[max-block-size:var(--available-height,100dvh)]",
  "origin-(--transform-origin) [transition:opacity_var(--motion-base),transform_var(--motion-base)]",
  "data-ending-style:[transition:opacity_var(--motion-exit),transform_var(--motion-exit)]",
  "motion-reduce:[transition:opacity_var(--motion-exit)] motion-reduce:data-ending-style:[transition:opacity_var(--motion-exit)]",
  "data-[side=top]:[--tm-float-y:4px] data-[side=bottom]:[--tm-float-y:-4px] data-[side=left]:[--tm-float-x:4px] data-[side=right]:[--tm-float-x:-4px]",
  "[&:is([data-starting-style],[data-ending-style])]:[transform:translate(var(--tm-float-x,0px),var(--tm-float-y,0px))_scale(.98)]",
  "motion-reduce:[&:is([data-starting-style],[data-ending-style])]:[transform:none]",
  overlayFadeClass,
].join(" ");
