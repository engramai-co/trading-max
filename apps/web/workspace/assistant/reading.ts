"use client";

import type { components } from "@/lib/api-schema";
import { useQuery } from "@tanstack/react-query";
import type { Reading } from "./evidence";
import { abortReason, signalAfterTimeout } from "../abort";
import { useAssistant } from "./context";

function drainReadingStream(
  reader: ReadableStreamDefaultReader<string>,
  signal: AbortSignal,
  parseChunk: (chunk: string) => boolean,
  onEndedBeforeTerminal: () => void,
  onErrorBeforeTerminal: (error: unknown) => void,
) {
  let settled = false;
  let ended = false;
  let cancelPromise: Promise<unknown> | undefined;

  const cancelReader = (reason?: unknown) => {
    cancelPromise ??= reader.cancel(reason).catch(() => undefined);
    return cancelPromise;
  };

  const onAbort = () => {
    const reason = abortReason(signal);
    if (!settled) {
      settled = true;
      onErrorBeforeTerminal(reason);
    }
    void cancelReader(reason);
  };

  signal.addEventListener("abort", onAbort, { once: true });

  void (async () => {
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          ended = true;
          if (!settled) {
            settled = true;
            if (signal.aborted) onErrorBeforeTerminal(abortReason(signal));
            else onEndedBeforeTerminal();
          }
          return;
        }
        if (settled) continue;
        if (parseChunk(value)) {
          settled = true;
          const caller = signalAfterTimeout(signal);
          if (caller !== signal) {
            signal.removeEventListener("abort", onAbort);
            signal = caller;
            signal.addEventListener("abort", onAbort, { once: true });
          }
        }
      }
    } catch (error) {
      if (!settled) {
        settled = true;
        onErrorBeforeTerminal(signal.aborted ? abortReason(signal) : error);
      }
    } finally {
      signal.removeEventListener("abort", onAbort);
      if (cancelPromise) await cancelPromise;
      else if (!ended) await cancelReader();
      reader.releaseLock();
    }
  })();
}

export type ReadingRequest = { role: string; context: Record<string, unknown>; snapshotId?: string; cachedOnly?: boolean; latest?: boolean };
export async function fetchReading(request: ReadingRequest, signal: AbortSignal, onReading?: () => void, onLines?: (lines: Reading["lines"]) => void): Promise<Reading | null> {
  if (signal.aborted) throw abortReason(signal);
  const { role, ...body } = request;
  const response = await fetch("/api/backend/assistant/roles/" + encodeURIComponent(role) + "/reading", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal, cache: "no-store",
  });
  if (!response.ok) {
    const code = (await response.json().catch(() => null))?.detail?.code;
    const known = ["assistant_role_unknown", "assistant_context_invalid", "assistant_snapshot_missing",
      "assistant_busy", "assistant_disabled", "assistant_consent_required", "assistant_settings_changed", "assistant_unavailable",
      "model_daily_limit", "model_monthly_limit", "model_price_unknown",
      "model_concurrency_limit", "model_rate_limit", "provider_circuit_open",
      "request_too_large", "provider_not_configured", "provider_auth_failed", "provider_rate_limited"];
    throw new Error(known.includes(code) ? code : "assistant_unavailable");
  }
  if (!response.body) throw new Error("assistant_unavailable");
  if (signal.aborted) {
    const reason = abortReason(signal);
    await response.body.cancel(reason).catch(() => undefined);
    throw reason;
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  return await new Promise<Reading | null>((resolve, reject) => {
    let buffer = "";
    drainReadingStream(
      reader,
      signal,
      (chunk) => {
        buffer += chunk;
        let end = buffer.indexOf("\n");
        while (end >= 0) {
          const event: components["schemas"]["ReadingEvent"] = JSON.parse(buffer.slice(0, end));
          buffer = buffer.slice(end + 1);
          if (event.type === "result" && event.reading) {
            resolve(event.reading);
            return true;
          }
          if (event.type === "empty") {
            resolve(null);
            return true;
          }
          if (event.type === "error") {
            reject(new Error(event.code ?? "assistant_unavailable"));
            return true;
          }
          if (event.type === "reading") onReading?.();
          if (event.type === "lines" && event.lines) onLines?.(event.lines);
          end = buffer.indexOf("\n");
        }
        return false;
      },
      () => reject(new Error("assistant_interrupted")),
      (error) => reject(error),
    );
  });
}
const quickRoles = new Set([
  "market-map", "market-sector", "exposure", "attribution",
  "diagnosis", "your-position", "key-moment", "company-summary",
]);

export function useRoleReading(request: ReadingRequest, enabled: boolean, onLines?: (lines: Reading["lines"]) => void) {
  const assistant = useAssistant();
  const active = enabled && (quickRoles.has(request.role) ? assistant.ready : assistant.chatReady);
  const query = useQuery({
    queryKey: ["assistant-reading", request],
    queryFn: ({ signal }) => fetchReading(request, signal, undefined, onLines),
    enabled: active, refetchInterval: query => request.cachedOnly && (request.latest || request.role === "habits" && !query.state.data) ? 30_000 : false,
    refetchIntervalInBackground: false,
    refetchOnMount: request.snapshotId ? "always" : true,
    staleTime: request.latest ? 60_000 : Infinity, retry: false,
  });
  return { ...query, isPending: active && query.isPending };
}
