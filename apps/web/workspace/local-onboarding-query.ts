import type { QueryClient } from "@tanstack/react-query";
import type { components } from "@/lib/api-schema";
import { dashboardLensLatestKey } from "@/lib/dashboard-query";
import { api } from "./data";

export type LocalWorkspaceStatus = components["schemas"]["LocalWorkspaceStatus"];
export const LOCAL_ONBOARDING_QUERY_KEY = ["local-onboarding"] as const;

export function fetchLocalWorkspaceStatus(signal?: AbortSignal) {
  return api<LocalWorkspaceStatus>("/local-workspace", { signal });
}

/** Record balance confirmation and reset only the live overview summary lens so historical snapshots stay cached. */
export function applyLocalWorkspaceConfirmation(client: QueryClient, data: LocalWorkspaceStatus) {
  client.setQueryData(LOCAL_ONBOARDING_QUERY_KEY, data);
  return client.resetQueries({
    queryKey: dashboardLensLatestKey("overview", undefined, { detail: "summary" }),
    exact: true,
  });
}
