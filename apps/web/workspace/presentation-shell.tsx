"use client";

import { useEffect, type ReactNode } from "react";
import { useBreakpoint } from "@/lib/hooks";
import { LocalWorkspaceContext } from "./loading-context";
import { AssistantProvider } from "./assistant/context";
import { scheduleWorkspaceDrawerPreload } from "./overlay";
import { WorkspaceShell } from "./shell";

export function PresentationShell({ children, localWorkspace }: { children: ReactNode; localWorkspace: boolean }) {
  const phone = useBreakpoint("phone");
  useEffect(() => {
    if (phone) return scheduleWorkspaceDrawerPreload();
  }, [phone]);
  return <LocalWorkspaceContext.Provider value={localWorkspace}>
    <AssistantProvider><WorkspaceShell>{children}</WorkspaceShell></AssistantProvider>
  </LocalWorkspaceContext.Provider>;
}
