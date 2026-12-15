import type { components } from "./api-schema";

export type ConnectedAIStatus = components["schemas"]["ConnectedAIStatus"];
export type ConnectedAIAction = components["schemas"]["ConnectedAIChange"]["action"];
export const connectedAIActions: ConnectedAIAction[] = ["connect", "cancel", "pause", "resume", "disconnect"];

export const maxConnectUrl = "https://connect.tradingmax.engramai.co/";
export const mcpUrl = maxConnectUrl + "mcp";

export function approvalUrl(status: ConnectedAIStatus) {
  if (status.state !== "awaiting_approval" || !status.userCode || status.error) return null;
  const url = new URL("device", maxConnectUrl);
  url.searchParams.set("code", status.userCode);
  return url.href;
}

export function connectionControls({ state, error }: ConnectedAIStatus): ConnectedAIAction[] {
  if (state === "unavailable") return [];
  if (error === "revocation_pending") return ["disconnect"];
  if (error === "not_ready") return state === "disconnected" ? [] : ["disconnect"];
  switch (state) {
    case "disconnected":
    case "revoked":
      return ["connect"];
    case "awaiting_approval":
      return ["cancel"];
    case "connecting":
    case "connected":
    case "reconnecting":
      return ["pause", "disconnect"];
    case "paused":
      return ["resume", "disconnect"];
    case "outdated":
      return ["disconnect"];
    case "replaced":
      return ["connect", "disconnect"];
    case "error":
      return error === "credential_store_unavailable" || error === "gateway_unavailable"
        ? ["connect", "disconnect"] : ["connect"];
    default:
      return [];
  }
}
