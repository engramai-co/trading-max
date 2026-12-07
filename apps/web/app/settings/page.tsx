import { Suspense } from "react";
import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { SettingsWorkspace } from "@/workspace/settings";
import { Pending } from "@/workspace/foundation";
export const dynamic = "force-dynamic";

export default function Page() {
  return (
    <Suspense fallback={<Pending />}>
      <SettingsWorkspace localWorkspace={isLocalWorkstationMode()} />
    </Suspense>
  );
}
