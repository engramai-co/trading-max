import "server-only";

import { createHash } from "node:crypto";
import { backendUrl } from "./backend";

export function snapshotCacheScope() {
  if (process.env.TRADING_MAX_WEB_CACHE_SCOPE) return process.env.TRADING_MAX_WEB_CACHE_SCOPE;
  return createHash("sha256")
    .update(JSON.stringify([process.env.TRADING_MAX_ENV, backendUrl()]))
    .digest("hex");
}
