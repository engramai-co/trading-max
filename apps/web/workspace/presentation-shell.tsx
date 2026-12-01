"use client";

import { usePathname } from "next/navigation";
import { useEffect, type ReactNode } from "react";
import { useBreakpoint } from "@/lib/hooks";
import { auxiliaryPage, desktopPage } from "./desktop-routing";
import { DesktopSurface } from "./desktop-surfaces";
import { LocalWorkspaceContext } from "./loading-context";
import { AssistantProvider } from "./assistant/context";
import { scheduleWorkspaceDrawerPreload } from "./overlay";
import { WorkspaceShell } from "./shell";

import { Demonstration } from "./demonstration";

export function PresentationShell({ children, localWorkspace, demonstration }: { children: ReactNode; localWorkspace: boolean; demonstration: boolean }) {
  const pathname = usePathname();
  const phone = useBreakpoint("phone");
  useEffect(() => {
    if (phone) return scheduleWorkspaceDrawerPreload();
  }, [phone]);
  return <LocalWorkspaceContext.Provider value={localWorkspace}>
    <Demonstration.Provider value={demonstration}>
      {auxiliaryPage(pathname)
        ? <DesktopSurface localWorkspace={localWorkspace} demonstration={demonstration}>{children}</DesktopSurface>
        : <AssistantProvider><WorkspaceShell desktop={desktopPage(pathname) !== null} localWorkspace={localWorkspace} demonstration={demonstration}>{children}</WorkspaceShell></AssistantProvider>}
    </Demonstration.Provider>
  </LocalWorkspaceContext.Provider>;
}
