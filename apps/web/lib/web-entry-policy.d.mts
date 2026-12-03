export declare const DUPLICATE_HEADER: unique symbol;

export type HeaderValue = string | typeof DUPLICATE_HEADER | null | undefined;

export interface HostEntry {
  host: string;
  port: string | null;
}

export interface ParsedAuthority extends HostEntry {
  kind: "ipv4" | "ipv6" | "dns";
  canonical: string;
}

export interface HostPolicy {
  enforced: boolean;
  mode: string;
  entries: HostEntry[];
  warning: string | null;
}

export type HostPolicyDecision =
  | {
      allowed: true;
      enforced: boolean;
      normalizedPath: string | null;
    }
  | {
      allowed: false;
      status: 403;
      code: "host_not_allowed" | "connect_not_allowed";
      message: string;
    };

export declare function parsePort(raw: string | undefined | null): string | null;
export declare function parseIpv4(raw: string): string | null;
export declare function parseIpv6Inner(raw: string): string | null;
export declare function parseAuthority(raw: HeaderValue): ParsedAuthority | null;
export declare function parseAllowedHostEntry(raw: string | undefined | null): HostEntry | null;
export declare function parseRequestTarget(
  rawUrl: string | undefined | null,
  method?: string,
):
  | { ok: true; authority: ParsedAuthority | null; normalizedPath: string | null }
  | { ok: false };
export declare function isDesktopMode(env?: Record<string, string | undefined>): boolean;
export declare function isHostAllowed(
  parsed: HostEntry,
  entries: ReadonlyArray<HostEntry>,
): boolean;
export declare function resolveHostPolicy(
  env?: Record<string, string | undefined>,
): HostPolicy;
export declare function evaluateHostRequest(input: {
  method?: string;
  rawUrl?: string | null;
  hostHeader: HeaderValue;
  policy: HostPolicy;
}): HostPolicyDecision;
