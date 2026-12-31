"use client";

import { queryOptions, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, type ReactNode } from "react";
import { useLocale } from "@/components/locale-provider";
import { Button } from "@/components/ui/button";
import type { components } from "@/lib/api-schema";
import { OVERVIEW_LAYOUT_ACTIVE_KEY, OVERVIEW_LAYOUT_PREFIX } from "@/lib/overview-layout-storage";
import { snapshotCacheStorageKey } from "@/lib/snapshot-cache";
import { withTimeoutSignal } from "@/workspace/abort";
import { sessionCheckEvent } from "@/workspace/data";
import { clearMemoryNoteDrafts, noteDraftPrefix } from "@/workspace/research-note-draft";

const sessionKey = ["device-sessions"] as const;
const path = "/api/backend/device-sessions";
type ActiveSessions = components["schemas"]["ActiveSessions"];
const Sessions = createContext<ActiveSessions | undefined>(undefined);

export function useDeviceSessions() {
  return useContext(Sessions);
}

export function deviceSessionQuery(enroll: boolean) {
  return queryOptions({
    queryKey: sessionKey,
    queryFn: ({ client, signal }) => withTimeoutSignal(signal, 8_000, async (signal) => {
      const previous = client.getQueryData<ActiveSessions | null>(sessionKey);
      if (previous === null) return null;
      if (enroll && !previous) {
        const result = await fetch(path, {
          method: "POST", body: "{}", headers: { "Content-Type": "application/json" }, cache: "no-store", signal,
        });
        if (result.status === 401) return null;
        if (!result.ok) throw new Error("Device registration failed");
      }
      const response = await fetch(path, { cache: "no-store", signal });
      if (response.status === 401) return null;
      if (!response.ok) throw new Error("Session check failed");
      const current = await response.json() as ActiveSessions;
      return previous && previous.currentId !== current.currentId ? null : current;
    }),
    enabled: query => query.state.data !== null,
    refetchInterval: 12_000,
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: "always",
    retry: false,
    staleTime: 0,
  });
}

export function clearDeviceCache(client: QueryClient) {
  client.removeQueries({ predicate: query => query.queryKey[0] !== sessionKey[0] });
  client.getMutationCache().clear();
  clearMemoryNoteDrafts();
  for (const name of ["localStorage", "sessionStorage"] as const) {
    try {
      const storage = globalThis[name];
      for (let i = storage.length - 1; i >= 0; i--) {
        const key = storage.key(i);
        if (key && (key === snapshotCacheStorageKey || key === OVERVIEW_LAYOUT_ACTIVE_KEY ||
          key.startsWith(OVERVIEW_LAYOUT_PREFIX) || key.startsWith(noteDraftPrefix) ||
          key.startsWith("tm-research-zoom:"))) storage.removeItem(key);
      }
    } catch {}
  }
}

export function DeviceSession({ enroll, children }: { enroll: boolean; children: ReactNode }) {
  const client = useQueryClient();
  const { locale } = useLocale();
  const { data, isError, refetch } = useQuery(deviceSessionQuery(enroll));
  const ended = data === null;
  useEffect(() => {
    if (ended) {
      clearDeviceCache(client);
      return;
    }
    const check = () => { void refetch({ cancelRefetch: false }); };
    window.addEventListener("pageshow", check);
    window.addEventListener(sessionCheckEvent, check);
    return () => {
      window.removeEventListener("pageshow", check);
      window.removeEventListener(sessionCheckEvent, check);
    };
  }, [client, ended, refetch]);
  if (ended || (enroll && !data)) {
    const zh = locale === "zh";
    return <main className="grid min-h-dvh place-content-center justify-items-center gap-4">
      {ended && <p role="alert">{zh ? "此设备的会话已结束。" : "This session has ended."}</p>}
      {ended || isError
        ? <Button onClick={() => window.location.reload()}>{zh ? "重新打开" : "Reload"}</Button>
        : <progress aria-label={zh ? "正在打开" : "Opening"} />}
    </main>;
  }
  return <Sessions.Provider value={data}>{children}</Sessions.Provider>;
}

export function refreshSessions(client: QueryClient) {
  return client.invalidateQueries({ queryKey: sessionKey });
}
