import "server-only";

import { backendFetch, backendUrl } from "@/lib/backend";
import {
  backendUnavailable,
  JSON_MEDIA_TYPES,
  boundedBody,
  MAX_REQUEST_BYTES,
  validateWriteRequest,
} from "@/lib/backend-proxy";

export const ASSISTANT_MAX_REQUEST_BYTES = MAX_REQUEST_BYTES;
const FORWARDED_RESPONSE_HEADERS = [
  "content-type", "x-vercel-ai-ui-message-stream", "x-assistant-snapshot-id",
] as const;

export async function proxyAssistantChat(request: Request, path = "/v1/assistant/chat"): Promise<Response> {
  const format = new URL(request.url).searchParams.get("format");
  const suffix = format ? `?${new URLSearchParams({ format })}` : "";
  return proxyAssistantStream(request, path + suffix, "text/event-stream");
}

export async function proxyAssistantStream(request: Request, path: string, accept: string): Promise<Response> {
  const rejected = validateWriteRequest(request, { allowedMediaTypes: JSON_MEDIA_TYPES });
  if (rejected) return rejected;
  if (!backendUrl()) return backendUnavailable();
  const body = await boundedBody(request, ASSISTANT_MAX_REQUEST_BYTES);
  if (body instanceof Response) return body;
  let upstream: Response;
  try {
    upstream = await backendFetch(path, {
      method: "POST",
      body,
      headers: { "Content-Type": "application/json", Accept: accept },
      signal: request.signal,
    });
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      return new Response(null, { status: 499 });
    }
    return backendUnavailable("Portfolio backend is unavailable");
  }
  const headers = new Headers({
    "Cache-Control": "private, no-store, no-transform",
    "X-Accel-Buffering": "no",
  });
  for (const name of FORWARDED_RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) headers.set(name, value);
  }
  return new Response(upstream.body, { status: upstream.status, headers });
}
