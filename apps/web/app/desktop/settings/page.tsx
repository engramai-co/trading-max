import { SettingsWorkspace } from "@/workspace/settings";

export const dynamic = "force-dynamic";

export default function Page() {
  return <SettingsWorkspace localWorkspace={Boolean(process.env.TRADING_MAX_DESKTOP_WORKSPACE_ID)} desktop />;
}
