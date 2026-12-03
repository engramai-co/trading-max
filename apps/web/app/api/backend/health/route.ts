import { backendUrl } from "@/lib/backend";
import { proxyToBackend } from "@/lib/backend-proxy";
import { webComponentRuntimeStatus } from "@/lib/health-server";
import { webBuildHeader } from "@/lib/web-build";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const response = backendUrl()
    ? await proxyToBackend("/health", { signal: request.signal })
    : Response.json({ status: "local-fallback", service: "trading-max-web" });
  const headers = new Headers(response.headers);
  headers.set("Cache-Control", "private, no-store");
  headers.delete("content-length");
  headers.delete("content-encoding");
  const webStatus = webComponentRuntimeStatus();
  const resolvedBuildId = webStatus?.buildId ?? undefined;
  if (resolvedBuildId) headers.set(webBuildHeader, resolvedBuildId);

  if (webStatus && headers.get("content-type")?.includes("application/json")) {
    const body = await response.text();
    try {
      const parsed: unknown = JSON.parse(body);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const record = parsed as Record<string, unknown>;
        if ("service" in record) {
          return new Response(JSON.stringify({ ...record, web: webStatus }), {
            status: response.status,
            headers,
          });
        }
      }
    } catch {
      // Preserve upstream payload verbatim if it is not valid JSON.
    }
    return new Response(body, { status: response.status, headers });
  }
  return new Response(response.body, { status: response.status, headers });
}
