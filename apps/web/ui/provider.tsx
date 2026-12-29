"use client";

import { TooltipProvider, overlayCloseDelay, overlayHoverDelay } from "@/components/ui/tooltip";
import { QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";

import { ColorSchemeProvider } from "@/components/color-scheme-provider";
import { DEFAULT_COLOR_SCHEME } from "@/lib/color-scheme";
import { DeviceSession } from "@/ui/device-session";
import { PublicationProvider } from "@/ui/publication-provider";
import { FinePointerProvider } from "@/ui/pointer";
import { SnapshotCacheProvider } from "@/ui/snapshot-cache-provider";
import { createQueryClient } from "@/ui/query-client";

export function TradingMaxProvider({
  children, scope, session,
}: Readonly<{ children: React.ReactNode; scope: string; session?: "existing" | "new" }>) {
  const [queryClient] = useState(createQueryClient);

  const workspace = (
    <SnapshotCacheProvider scope={scope}>
      <PublicationProvider>
        <FinePointerProvider>
          <TooltipProvider delay={overlayHoverDelay} closeDelay={overlayCloseDelay} timeout={overlayCloseDelay}>
            {children}
          </TooltipProvider>
        </FinePointerProvider>
      </PublicationProvider>
    </SnapshotCacheProvider>
  );
  return (
    <ColorSchemeProvider defaultColorScheme={DEFAULT_COLOR_SCHEME}>
      <QueryClientProvider client={queryClient}>
        {session ? <DeviceSession enroll={session === "new"}>{workspace}</DeviceSession> : workspace}
      </QueryClientProvider>
    </ColorSchemeProvider>
  );
}
