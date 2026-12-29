import "server-only";

import { createHash } from "node:crypto";
import { cookies, headers } from "next/headers";

import { isLoopbackHost } from "./local-workstation";
import { parseAuthority } from "./web-entry-policy.mjs";

export const secureSession = "__Host-tm-device";
export const loopbackSession = "tm-device-" + (process.env.PORT || "3413");

export function webSessionsEnabled() {
  return process.env.TRADING_MAX_WEB_SESSIONS === "1";
}

export async function currentDevice() {
  if (!webSessionsEnabled()) return;
  const jar = await cookies();
  const remote = jar.get(secureSession);
  if (remote) return { name: secureSession, value: remote.value };
  const local = jar.get(loopbackSession);
  if (!local) return;
  const incoming = await headers();
  const host = parseAuthority(incoming.get("x-forwarded-host") ?? incoming.get("host"));
  if (host && isLoopbackHost(host.host) && incoming.get("x-forwarded-proto") !== "https") {
    return { name: loopbackSession, value: local.value };
  }
}

export async function historySessionKey() {
  const device = await currentDevice();
  return device ? createHash("sha256").update(device.value).digest("hex") : "";
}
