import { execFileSync } from "node:child_process";
import { accessSync, constants, realpathSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  parseAuthority,
  parseIpv4,
  parseIpv6Inner,
} from "../../apps/web/lib/web-entry-policy.mjs";

export const USUAL_TAILSCALE_PATHS = Object.freeze([
  "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
  "/opt/homebrew/bin/tailscale",
  "/usr/local/bin/tailscale",
]);

function isExecutable(candidate) {
  try {
    accessSync(candidate, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

/**
 * Find candidate Tailscale CLI paths using TRADING_MAX_TAILSCALE_BINARY when set,
 * otherwise checking standard macOS CLI locations and PATH.
 * @param {Record<string, string | undefined>} [env]
 * @returns {string[]}
 */
export function findTailscaleCandidates(env = process.env) {
  const explicit = (env.TRADING_MAX_TAILSCALE_BINARY ?? "").trim();
  if (explicit) {
    return isExecutable(explicit) ? [explicit] : [];
  }

  const seen = new Set();
  const candidates = [];
  const add = (candidate) => {
    if (!candidate || seen.has(candidate)) return;
    if (isExecutable(candidate)) {
      seen.add(candidate);
      candidates.push(candidate);
    }
  };

  for (const candidate of USUAL_TAILSCALE_PATHS) {
    add(candidate);
  }
  const pathEnv = env.PATH ?? "";
  for (const dir of pathEnv.split(path.delimiter)) {
    if (!dir) continue;
    add(path.join(dir, "tailscale"));
  }
  return candidates;
}

/**
 * Parse `tailscale status --json` output into normalized allowed host entries.
 * Discovery is complete only when BackendState is Running and Self.DNSName,
 * at least one valid IPv4 address, and at least one valid IPv6 address in
 * Self.TailscaleIPs are all present with no invalid entries.
 * @param {string} rawJson
 * @returns {{ hosts: string[]; error: string | null }}
 */
export function parseTailscaleStatusJson(rawJson) {
  let payload;
  try {
    payload = JSON.parse(rawJson);
  } catch {
    return { hosts: [], error: "tailscale status returned invalid JSON" };
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return { hosts: [], error: "tailscale status payload is empty" };
  }
  if (typeof payload.BackendState !== "string" || !payload.BackendState.trim()) {
    return { hosts: [], error: "tailscale BackendState is missing" };
  }
  if (payload.BackendState !== "Running") {
    return {
      hosts: [],
      error: `tailscale BackendState is ${payload.BackendState}`,
    };
  }
  const self = payload.Self;
  if (!self || typeof self !== "object" || Array.isArray(self)) {
    return { hosts: [], error: "tailscale status has no Self record" };
  }

  const problems = [];
  let dnsHost = null;
  if (self.DNSName === undefined || self.DNSName === null || self.DNSName === "") {
    problems.push("missing Self.DNSName");
  } else if (typeof self.DNSName !== "string" || self.DNSName !== self.DNSName.trim()) {
    problems.push("invalid Self.DNSName");
  } else {
    const parsedDns = parseAuthority(self.DNSName);
    if (!parsedDns || parsedDns.kind !== "dns" || parsedDns.port !== null) {
      problems.push("invalid Self.DNSName");
    } else {
      dnsHost = parsedDns.host;
    }
  }

  const ipHosts = [];
  const seen = new Set();
  let hasIpv4 = false;
  let hasIpv6 = false;
  const invalidIps = [];

  if (!Array.isArray(self.TailscaleIPs)) {
    problems.push("missing Self.TailscaleIPs");
  } else {
    for (const rawIp of self.TailscaleIPs) {
      if (typeof rawIp !== "string" || !rawIp || rawIp !== rawIp.trim()) {
        invalidIps.push(String(rawIp));
        continue;
      }
      const ipv4 = parseIpv4(rawIp);
      if (ipv4) {
        hasIpv4 = true;
        if (!seen.has(ipv4)) {
          seen.add(ipv4);
          ipHosts.push(ipv4);
        }
        continue;
      }
      const ipv6 = parseIpv6Inner(rawIp);
      if (ipv6) {
        hasIpv6 = true;
        if (!seen.has(ipv6)) {
          seen.add(ipv6);
          ipHosts.push(ipv6);
        }
        continue;
      }
      invalidIps.push(rawIp);
    }
    if (invalidIps.length > 0) {
      problems.push(`invalid Self.TailscaleIPs (${invalidIps.join(", ")})`);
    }
    if (!hasIpv4) {
      problems.push("missing Tailscale IPv4");
    }
    if (!hasIpv6) {
      problems.push("missing Tailscale IPv6");
    }
  }

  if (problems.length > 0 || !dnsHost || !hasIpv4 || !hasIpv6) {
    return {
      hosts: [],
      error: `tailscale status incomplete: ${problems.join(", ")}`,
    };
  }
  return { hosts: [dnsHost, ...ipHosts], error: null };
}

/**
 * Resolve the local host's Tailscale DNS name and IPv4/IPv6 addresses via `tailscale status --json`.
 * Never throws; returns `{ hosts: [], error }` when unavailable.
 * @param {{
 *   env?: Record<string, string | undefined>;
 *   exec?: typeof execFileSync;
 *   timeoutMs?: number;
 * }} [options]
 * @returns {{ hosts: string[]; error: string | null }}
 */
export function resolveTailnetHosts(options = {}) {
  const env = options.env ?? process.env;
  const exec = options.exec ?? execFileSync;
  const timeoutMs = options.timeoutMs ?? 3000;

  const explicit = (env.TRADING_MAX_TAILSCALE_BINARY ?? "").trim();
  const candidates = findTailscaleCandidates(env);
  if (candidates.length === 0) {
    return {
      hosts: [],
      error: explicit
        ? "TRADING_MAX_TAILSCALE_BINARY is not executable"
        : "tailscale CLI not found",
    };
  }

  let lastError = "tailscale status failed";
  for (const bin of candidates) {
    try {
      const stdout = exec(bin, ["status", "--json"], {
        encoding: "utf8",
        timeout: timeoutMs,
        stdio: ["ignore", "pipe", "pipe"],
      });
      const parsed = parseTailscaleStatusJson(stdout);
      if (!parsed.error && parsed.hosts.length > 0) {
        return parsed;
      }
      if (parsed.error) {
        lastError = parsed.error;
      }
    } catch (error) {
      const reason =
        error && typeof error === "object" && "code" in error && error.code === "ETIMEDOUT"
          ? "tailscale status timed out"
          : "tailscale status command failed";
      lastError = reason;
    }
  }

  return { hosts: [], error: lastError };
}

function sanitizeSingleLine(text) {
  return String(text ?? "")
    .replace(/[\r\n]+/g, " ")
    .trim();
}

function isMainModule() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
  }
}

if (isMainModule()) {
  const result = resolveTailnetHosts();
  const line1 = result.hosts.join(",");
  const line2 = sanitizeSingleLine(result.error ?? "");
  process.stdout.write(`${line1}\n${line2}\n`);
}
