import type http from "node:http";
import type { HostPolicyDecision } from "../../apps/web/lib/web-entry-policy.mjs";

export declare function extractRawHostHeader(
  rawHeaders: readonly string[] | undefined,
  fallbackHeaders?: Record<string, string | string[] | undefined>,
): string | symbol | null;

export declare function inspectRawHttpRequest(
  req: {
    method?: string;
    url?: string;
    rawHeaders?: readonly string[];
    headers?: Record<string, string | string[] | undefined>;
  },
  env?: Record<string, string | undefined>,
  onWarning?: (message: string) => void,
): HostPolicyDecision;

export declare function wrapRequestListener(
  listener: http.RequestListener,
): http.RequestListener;

export declare function wrapServerUpgrade(server: http.Server): http.Server;

export declare function wrapServerConnect(server: http.Server): http.Server;

export declare function installStandaloneHttpGuard(): void;
