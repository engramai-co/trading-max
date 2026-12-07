import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { OverviewWorkspace } from "@/workspace/overview";
export const dynamic = "force-dynamic";
export default function Page() {
  return <OverviewWorkspace localWorkspace={isLocalWorkstationMode()} />;
}
