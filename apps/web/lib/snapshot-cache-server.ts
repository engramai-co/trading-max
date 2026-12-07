import "server-only";

import { createHash } from "node:crypto";
import { backendUrl } from "./backend";

export function snapshotCacheScope() {
  const root = process.env.TRADING_MAX_STATE_ROOT;
  return createHash("sha256")
    .update(JSON.stringify([process.env.TRADING_MAX_ENV, root, backendUrl()]))
    .digest("hex");
}
