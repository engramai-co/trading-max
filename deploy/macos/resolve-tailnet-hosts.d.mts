import type { execFileSync } from "node:child_process";

export declare const USUAL_TAILSCALE_PATHS: readonly string[];

export declare function findTailscaleCandidates(
  env?: Record<string, string | undefined>,
): string[];

export declare function parseTailscaleStatusJson(rawJson: string): {
  hosts: string[];
  error: string | null;
};

export declare function resolveTailnetHosts(options?: {
  env?: Record<string, string | undefined>;
  exec?: typeof execFileSync;
  timeoutMs?: number;
}): {
  hosts: string[];
  error: string | null;
};
