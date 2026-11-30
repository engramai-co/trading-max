import { HealthWorkspace } from "@/workspace/health";

export const dynamic = "force-dynamic";

export default async function Page({ searchParams }: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { scope } = await searchParams;
  return <HealthWorkspace
    desktop
    initialScope={scope === "cfd" ? "cfd" : "all"}
    localWorkspace={Boolean(process.env.TRADING_MAX_DESKTOP_WORKSPACE_ID)}
    readOnly={process.env.TRADING_MAX_ENV === "desktop-preview"}
  />;
}
