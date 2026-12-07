import { queryOptions, type QueryClient } from "@tanstack/react-query";
import type { components } from "@/lib/api-schema";
import { dashboardLensLatestKey } from "@/lib/dashboard-query";
import { api, ApiError } from "./data";

export type LocalWorkspaceStatus = components["schemas"]["LocalWorkspaceStatus"];
export const LOCAL_ONBOARDING_QUERY_KEY = ["local-onboarding"] as const;
export const LOCAL_ONBOARDING_POLL_INTERVAL_MS = 3000;

export function fetchLocalWorkspaceStatus(signal?: AbortSignal) {
  return api<LocalWorkspaceStatus>("/local-workspace", { signal });
}

export function parseLocalWorkspaceStatus(raw: unknown): LocalWorkspaceStatus | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  const candidate = raw as Partial<LocalWorkspaceStatus>;
  if (
    typeof candidate.confirmed !== "boolean" ||
    !Array.isArray(candidate.connectedAccounts) ||
    !candidate.readiness ||
    typeof candidate.readiness !== "object"
  ) {
    return undefined;
  }
  return candidate as LocalWorkspaceStatus;
}

export function isLocalWorkspaceUnavailableError(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

export function localWorkspaceRefetchInterval(state: {
  status: "pending" | "error" | "success";
  data: unknown;
  error: unknown;
}): number | false {
  if (isLocalWorkspaceUnavailableError(state.error)) return false;
  const data = parseLocalWorkspaceStatus(state.data);
  if (state.status === "success") {
    return data && !data.confirmed ? LOCAL_ONBOARDING_POLL_INTERVAL_MS : false;
  }
  if (state.status === "error") {
    if (state.data !== undefined && (!data || data.confirmed)) return false;
    return LOCAL_ONBOARDING_POLL_INTERVAL_MS;
  }
  return false;
}

export function localWorkspaceQueryOptions(
  fetcher: (signal?: AbortSignal) => Promise<LocalWorkspaceStatus> = fetchLocalWorkspaceStatus,
) {
  return queryOptions({
    queryKey: LOCAL_ONBOARDING_QUERY_KEY,
    queryFn: ({ signal }) => fetcher(signal),
    refetchInterval: (current) => localWorkspaceRefetchInterval(current.state),
    retry: (failureCount, error) => !isLocalWorkspaceUnavailableError(error) && failureCount < 1,
  });
}

export function applyLocalWorkspaceConfirmation(client: QueryClient, data: LocalWorkspaceStatus) {
  client.setQueryData(LOCAL_ONBOARDING_QUERY_KEY, data);
  return client.resetQueries({
    queryKey: dashboardLensLatestKey("overview", undefined, { detail: "summary" }),
    exact: true,
  });
}
