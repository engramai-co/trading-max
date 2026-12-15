import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { approvalUrl, isConfirmationId, type ConnectedAIChange, type ConnectedAIStatus } from "@/lib/connected-ai";
import { isLoopbackHost } from "@/lib/local-workstation";
import { withTimeoutSignal } from "./abort";
import { api, ApiError, jsonRequest, readApi } from "./data";

const path = "/settings/connected-ai";
export const connectedAIKey = ["settings", "connected-ai"] as const;

export function pollingStatus(status: ConnectedAIStatus) {
  return ["awaiting_approval", "connecting", "reconnecting"].includes(status.state);
}

export function connectedAIQueryOptions(pollStart: number) {
  return queryOptions({
    queryKey: connectedAIKey,
    queryFn: ({ signal }) => {
      if (!isLoopbackHost(window.location.hostname)) throw new ApiError("Direct loopback access required", 403);
      return readApi<ConnectedAIStatus>(path, signal);
    },
    refetchInterval: ({ state }) => {
      if (!state.data || (state.error instanceof ApiError && state.error.status === 403)) return false;
      if (state.data.state === "connected") return 15_000;
      const checks = state.dataUpdateCount + state.errorUpdateCount - pollStart;
      return pollingStatus(state.data) && checks < 300 ? 3000 : false;
    },
    refetchOnWindowFocus: "always",
    refetchOnMount: "always",
    retry: false,
    networkMode: "always",
    staleTime: 1000,
    gcTime: 0,
  });
}

export async function changeConnectedAI(client: QueryClient, { action, confirmationId }: ConnectedAIChange) {
  await client.cancelQueries({ queryKey: connectedAIKey });
  const body: ConnectedAIChange = { action };
  if (action === "connect" && confirmationId != null) {
    const status = client.getQueryData<ConnectedAIStatus>(connectedAIKey);
    if (!isConfirmationId(confirmationId) || confirmationId !== status?.confirmationId) {
      throw new Error("Balance confirmation changed");
    }
    body.confirmationId = confirmationId;
  }
  const next = await withTimeoutSignal(undefined, 20_000, (signal) =>
    api<ConnectedAIStatus>(path, { ...jsonRequest("POST", body), signal }));
  await client.cancelQueries({ queryKey: connectedAIKey });
  if (client.getQueryState(connectedAIKey)) client.setQueryData(connectedAIKey, next);
  return next;
}

export function openApprovalWindow(label: string) {
  let popup: Window | null = null;
  try {
    popup = window.open("about:blank", "_blank");
    if (popup) {
      popup.opener = null;
      popup.document.title = label;
      popup.document.body.textContent = label;
    }
    return popup;
  } catch {
    popup?.close();
    return null;
  }
}

export function finishApprovalWindow(popup: Window | null, status?: ConnectedAIStatus) {
  if (!popup || popup.closed) return;
  const url = status && approvalUrl(status);
  try {
    if (popup.location.href !== "about:blank") return;
    if (url) popup.location.replace(url);
    else popup.close();
  } catch {
    popup.close();
  }
}
