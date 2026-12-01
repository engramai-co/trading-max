/** Extra rhythm and pointer affordances for workspace reading tables. */
export const workspaceTableClass = [
  "[:where(&_.mx-table-button)]:text-left [:where(&_.mx-table-button)]:[border:0] [:where(&_.mx-table-button)]:p-0 [:where(&_.mx-table-button)]:bg-transparent [:where(&_.mx-table-button)]:text-inherit [:where(&_.mx-table-button)]:flex [:where(&_.mx-table-button)]:items-center [:where(&_.mx-table-button)]:gap-mx-sm [:where(&_.mx-table-button)]:w-full",
  "[@media(hover:hover)]:[:where(&_tbody_tr:hover)]:[background:var(--mx-soft)]",
  "[:where(&_td_small)]:block [:where(&_td_small)]:mt-[4px] [:where(&_td_small)]:text-[12px] [:where(&_td_small)]:text-muted-foreground",
  "[:where(&_th_small)]:block [:where(&_th_small)]:mt-[2px] [:where(&_th_small)]:text-[11px] [:where(&_th_small)]:font-normal [:where(&_th_small)]:tracking-normal [:where(&_th_small)]:text-(color:--mx-muted)",
  "phone-viewport:[:where(.mx-page_&_:is(td,tbody_th))]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&_:is(td,tbody_th))]:font-normal phone-viewport:[:where(.mx-page_&_:is(td,tbody_th))]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_&_thead_th)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&_thead_th)]:font-medium phone-viewport:[:where(.mx-page_&_thead_th)]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_&_:is(th,td)_small)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&_:is(th,td)_small)]:leading-[1.5]",
  "phone-viewport:[:where(.mx-page_.mx-desktop-holdings_&_td)]:[padding-block:var(--mx-space-items)]",
  "phone-viewport:pointer-coarse:[:where(.mx-page_&_tbody_a)]:relative",
  "phone-viewport:pointer-coarse:[:where(.mx-page_&_tbody_a)]:after:absolute phone-viewport:pointer-coarse:[:where(.mx-page_&_tbody_a)]:after:content-['']",
  "phone-viewport:pointer-coarse:[:where(.mx-page_&_tbody_a)]:after:[inset:min(0px,calc(50%-22px))]",
].join(" ");
