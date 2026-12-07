"use client";

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { publicationFromHealth, watchPublications } from "@/lib/publication";
import { refreshPublicationQueries } from "@/lib/publication-queries";
import { webBuildHeader, webBuildId } from "@/lib/web-build";
import type { HealthDetails } from "@/lib/types";

const WORKSPACE_PAGES = new Set([
  "",
  "holdings",
  "analytics",
  "sectors",
  "research",
  "review",
  "account-analysis",
  "settings",
  "health",
]);

function isWorkspacePath(pathname: string) {
  const path = pathname.replace(/\/$/, "");
  return WORKSPACE_PAGES.has(path.slice(1));
}

type PublicationStatus = {
  failed: boolean;
  retry: () => void;
  navigateBuild: (href: string, preventDefault?: () => void) => boolean;
  draftGuards: Set<symbol>;
};
const PublicationContext = createContext<PublicationStatus | null>(null);

export function PublicationProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient();
  const pendingBuild = useRef<string | null>(null);
  const [draftGuards] = useState(() => new Set<symbol>());
  const [failed, setFailed] = useState(false);
  const retry = useRef<() => void>(() => {});

  useEffect(() => {
    const watcher = watchPublications(async (signal, explicit) => {
      const existing = client.getQueryState<HealthDetails>(["workspace-health"]);
      if (existing?.status === "success" && existing.data?.health &&
          (!webBuildId || existing.data.buildId) && Date.now() - existing.dataUpdatedAt < 15_000) {
        return { ...publicationFromHealth(existing.data.health), buildId: existing.data.buildId };
      }
      const response = await fetch("/api/backend/health", { cache: "no-store", signal, priority: explicit ? "auto" : "low" });
      if (!response.ok) throw new Error("Publication check failed");
      return { ...publicationFromHealth(await response.json()), buildId: response.headers.get(webBuildHeader) };
    }, (publication) => {
      if (publication.buildId && webBuildId) {
        pendingBuild.current = publication.buildId === webBuildId ? null : publication.buildId;
      }
      setFailed(false);
      if (publication.runId) void refreshPublicationQueries(client, publication.runId);
    }, (failures) => {
      if (failures >= 2) setFailed(true);
    }, () => document.visibilityState === "visible");
    retry.current = watcher.retry;
    const reconnect = () => watcher.retry(false);
    const wake = watcher.wake;
    window.addEventListener("focus", wake);
    window.addEventListener("online", reconnect);
    window.addEventListener("offline", wake);
    document.addEventListener("visibilitychange", wake);
    wake();
    return () => {
      watcher.dispose();
      retry.current = () => {};
      window.removeEventListener("focus", wake);
      window.removeEventListener("online", reconnect);
      window.removeEventListener("offline", wake);
      document.removeEventListener("visibilitychange", wake);
    };
  }, [client]);

  const retryPublication = useCallback(() => retry.current(), []);
  const navigateBuild = useCallback((href: string, preventDefault?: () => void) => {
    if (!pendingBuild.current || draftGuards.size || client.isMutating()) return false;
    const current = window.location;
    const target = new URL(href, current.href);
    if (target.origin !== current.origin || !isWorkspacePath(target.pathname) ||
        target.pathname.replace(/\/$/, "") === current.pathname.replace(/\/$/, "")) return false;
    preventDefault?.();
    current.assign(target.href);
    return true;
  }, [client, draftGuards]);

  return <PublicationContext.Provider value={{ failed, retry: retryPublication, navigateBuild, draftGuards }}>
    {children}
  </PublicationContext.Provider>;
}

export function usePublicationFailure(updatedAt: number) {
  const status = useContext(PublicationContext);
  return status?.failed && updatedAt ? { updatedAt, retry: status.retry } : undefined;
}

export function useUnavailablePublicationRetry() {
  const status = useContext(PublicationContext);
  return status?.failed ? status.retry : undefined;
}

export function useBuildNavigation() {
  return useContext(PublicationContext)?.navigateBuild;
}

export function useBuildNavigationGuard(dirty: boolean) {
  const guards = useContext(PublicationContext)?.draftGuards;
  useLayoutEffect(() => {
    if (!dirty || !guards) return;
    const draft = Symbol();
    guards.add(draft);
    return () => { guards.delete(draft); };
  }, [dirty, guards]);
}
