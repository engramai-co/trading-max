import { proxyDeleteRequest } from "@/lib/backend-proxy";

export async function DELETE(request: Request, context: { params: Promise<{ id: string }> }) {
  const { id } = await context.params;
  return proxyDeleteRequest(`/v1/device-sessions/${encodeURIComponent(id)}`, request);
}
