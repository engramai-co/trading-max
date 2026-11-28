"use client";

import { TooltipProvider, overlayCloseDelay, overlayHoverDelay } from "@/components/ui/tooltip";
import { QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";

import { ColorSchemeProvider } from "@/components/color-scheme-provider";
import { DEFAULT_COLOR_SCHEME } from "@/lib/color-scheme";
import { PublicationProvider } from "@/ui/publication-provider";
import { FinePointerProvider } from "@/ui/pointer";
import type { SnapshotCacheEntry } from "@/lib/snapshot-cache";
import { SnapshotCacheProvider } from "@/ui/snapshot-cache-provider";
import { createQueryClient } from "@/ui/query-client";

export function TradingMaxProvider({
  children, scope, desktopCache,
}: Readonly<{ children: React.ReactNode; scope: string; desktopCache: { entries: SnapshotCacheEntry[] } | null }>) {
  const [queryClient] = useState(createQueryClient);

  return (
    <ColorSchemeProvider defaultColorScheme={DEFAULT_COLOR_SCHEME}>
      <QueryClientProvider client={queryClient}>
        <SnapshotCacheProvider scope={scope} desktop={desktopCache}>
          <PublicationProvider>
            <FinePointerProvider>
              <TooltipProvider delay={overlayHoverDelay} closeDelay={overlayCloseDelay} timeout={overlayCloseDelay}>
                {children}
              </TooltipProvider>
            </FinePointerProvider>
          </PublicationProvider>
        </SnapshotCacheProvider>
      </QueryClientProvider>
    </ColorSchemeProvider>
  );
}
