import { JSON_MEDIA_TYPES, proxyRawRequest } from "@/lib/backend-proxy";

export async function POST(request: Request) {
  return proxyRawRequest(
    "/v1/browser-events",
    request,
    "POST",
    { "Content-Type": "application/json" },
    512,
    JSON_MEDIA_TYPES,
  );
}
