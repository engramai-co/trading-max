import { proxyDeleteRequest, proxyToBackend } from "@/lib/backend-proxy";
export const dynamic = "force-dynamic";
export async function GET(request: Request) {
  let cursor: string | null = null;
  const response = await proxyToBackend(
    "/v1/assistant/conversations" + new URL(request.url).search,
    { signal: request.signal },
    (upstream) => { cursor = upstream.headers.get("X-Next-Cursor"); },
  );
  if (cursor) response.headers.set("X-Next-Cursor", cursor);
  return response;
}

export async function DELETE(request: Request) {
  return proxyDeleteRequest("/v1/assistant/conversations", request);
}
