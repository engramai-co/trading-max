"use client";

import { useLayoutEffect, useState } from "react";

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
