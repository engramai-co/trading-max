import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { HealthWorkspace } from "@/workspace/health";
export const dynamic = "force-dynamic";
export default function Page() {
  return <HealthWorkspace localWorkspace={isLocalWorkstationMode()} />;
}
