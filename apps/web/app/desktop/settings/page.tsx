import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { SettingsWorkspace } from "@/workspace/settings";

export const dynamic = "force-dynamic";

export default function Page() {
  return <SettingsWorkspace localWorkspace={isLocalWorkstationMode()} desktop />;
}
