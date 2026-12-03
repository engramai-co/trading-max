import { privateJsonResponse } from "@/lib/backend-proxy";
import { loadHealthDetails, webComponentRuntimeStatus } from "@/lib/health-server";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const details = await loadHealthDetails({
    signal: request.signal,
    includeOutcomes: request.headers.get("x-health-outcomes") !== "omit",
  });
  const buildId = webComponentRuntimeStatus()?.buildId || undefined;
  return privateJsonResponse({ ...details, buildId }, { status: 200 });
}
