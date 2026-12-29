import "server-only";

import { webComponentRuntimeStatus } from "@/lib/health-server";
import { resolveHostPolicy } from "@/lib/web-entry-policy.mjs";

export function startWebRuntimeTelemetry() {
  const status = webComponentRuntimeStatus();
  if (status) process.emit("trading-max:web-start", status, resolveHostPolicy(process.env).enforced);
}
