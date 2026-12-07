import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { HealthWorkspace } from "@/workspace/health";

export const dynamic = "force-dynamic";

export default async function Page({ searchParams }: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { scope } = await searchParams;
  return <HealthWorkspace
    desktop
    initialScope={scope === "cfd" ? "cfd" : "all"}
    localWorkspace={isLocalWorkstationMode()}
    readOnly={process.env.TRADING_MAX_ENV === "desktop-preview"}
  />;
}
