import { backendFetch } from "@/lib/backend";
import { privateJsonResponse } from "@/lib/backend-proxy";
import type { RefreshJob } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const id = new URL(request.url).searchParams.get("job");
  const missing = () => privateJsonResponse({ detail: "Update task not found" }, { status: 404 });
  if (!id || !/^[A-Za-z0-9_-]{1,128}$/.test(id)) return missing();
  try {
    const response = await backendFetch(`/v1/job-history/${id}`, {
      signal: request.signal,
      redirect: "error",
    });
    if (response.status === 401) return privateJsonResponse(null, { status: 401 });
    if (response.status === 404) {
      const payload = await response.json() as { detail?: { code?: string } };
      if (payload?.detail?.code === "job_history_not_found") return missing();
    } else if (response.ok) {
      const job = await response.json() as RefreshJob;
      if (job?.jobId === id && Array.isArray(job.stages)) return privateJsonResponse(job);
    }
  } catch {}
  return privateJsonResponse({ detail: "Update task unavailable" }, { status: 503 });
}
