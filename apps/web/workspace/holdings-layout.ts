"use client";

import { useLayoutEffect, useState } from "react";

// The CSS probe uses the same queries as the record variants. Keep the
// screen's mounted layout when the print sheet crosses those breakpoints.
export function useCompactRecords(probe: HTMLElement | null) {
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    if (!probe) return;
    const print = window.matchMedia("print");
    const sync = () => {
      if (!print.matches) setCompact(probe.getClientRects().length > 0);
    };
    const resize = new ResizeObserver(sync);
    resize.observe(probe);
    print.addEventListener("change", sync);
    sync();
    return () => {
      resize.disconnect();
      print.removeEventListener("change", sync);
    };
  }, [probe]);
  return compact;
}
