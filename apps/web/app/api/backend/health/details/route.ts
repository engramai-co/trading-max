import { privateJsonResponse } from "@/lib/backend-proxy";
import { loadHealthDetails, webComponentRuntimeStatus } from "@/lib/health-server";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const details = await loadHealthDetails({ signal: request.signal });
  if (details.errors.some(error => error.status === 401)) return privateJsonResponse(null, { status: 401 });
  const buildId = webComponentRuntimeStatus()?.buildId || undefined;
  return privateJsonResponse({ ...details, buildId }, { status: 200 });
}
