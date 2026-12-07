export const DUPLICATE_HEADER = Symbol("duplicate-header");

const PORT_PATTERN = /^[1-9][0-9]{0,4}$/;
const IPV4_OCTET_PATTERN = /^(?:0|[1-9][0-9]{0,2})$/;
const DNS_LABEL_PATTERN = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const INVALID_AUTHORITY_CHARS = /[\s,/?#\\@\x00-\x1f\x7f]/;
const CONTROL_OR_SPACE_CHARS = /[\s\x00-\x1f\x7f]/;
const SCHEME_PREFIX_PATTERN = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;

const LOOPBACK_ENTRIES = Object.freeze([
  Object.freeze({ host: "127.0.0.1", port: null }),
  Object.freeze({ host: "localhost", port: null }),
  Object.freeze({ host: "[::1]", port: null }),
]);

export function parsePort(raw) {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!PORT_PATTERN.test(trimmed)) return null;
  const value = Number(trimmed);
  return Number.isInteger(value) && value >= 1 && value <= 65535 ? String(value) : null;
}

export function parseIpv4(raw) {
  if (typeof raw !== "string") return null;
  const parts = raw.split(".");
  if (parts.length !== 4) return null;
  for (const part of parts) {
    if (!IPV4_OCTET_PATTERN.test(part)) return null;
    if (Number(part) > 255) return null;
  }
  return parts.join(".");
}

export function parseIpv6Inner(raw) {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed || !trimmed.includes(":") || trimmed.includes("[") || trimmed.includes("]")) {
    return null;
  }
  if (trimmed.includes("%") || INVALID_AUTHORITY_CHARS.test(trimmed)) {
    return null;
  }
  try {
    const parsed = new URL(`http://[${trimmed}]`);
    if (
      parsed.username ||
      parsed.password ||
      parsed.pathname !== "/" ||
      parsed.search ||
      parsed.hash ||
      !parsed.hostname.startsWith("[") ||
      !parsed.hostname.endsWith("]")
    ) {
      return null;
    }
    return parsed.hostname;
  } catch {
    return null;
  }
}

function parseDnsHostname(raw) {
  if (typeof raw !== "string") return null;
  const lowered = raw.toLowerCase();
  if (!lowered || INVALID_AUTHORITY_CHARS.test(lowered) || lowered.includes(":")) {
    return null;
  }
  const stripped = lowered.endsWith(".") ? lowered.slice(0, -1) : lowered;
  if (!stripped || stripped.startsWith(".") || stripped.endsWith(".") || stripped.includes("..")) {
    return null;
  }
  if (stripped.length > 253) return null;
  const labels = stripped.split(".");
  if (!labels.every((label) => DNS_LABEL_PATTERN.test(label))) {
    return null;
  }
  if (/^[0-9]+$/.test(labels[labels.length - 1])) {
    return null;
  }
  try {
    const parsed = new URL(`http://${stripped}`);
    if (parsed.hostname !== stripped) {
      return null;
    }
  } catch {
    return null;
  }
  return stripped;
}

export function parseAuthority(raw) {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.includes("://") || INVALID_AUTHORITY_CHARS.test(trimmed)) {
    return null;
  }
  const lowered = trimmed.toLowerCase();

  if (lowered.startsWith("[")) {
    const closeIndex = lowered.indexOf("]");
    if (closeIndex <= 1) return null;
    const inner = lowered.slice(1, closeIndex);
    const rest = lowered.slice(closeIndex + 1);
    let port = null;
    if (rest !== "") {
      if (!rest.startsWith(":")) return null;
      port = parsePort(rest.slice(1));
      if (!port) return null;
    }
    const ipv6 = parseIpv6Inner(inner);
    if (!ipv6) return null;
    return {
      host: ipv6,
      port,
      kind: "ipv6",
      canonical: port ? `${ipv6}:${port}` : ipv6,
    };
  }

  if (lowered.includes("[") || lowered.includes("]")) {
    return null;
  }
  const firstColon = lowered.indexOf(":");
  const lastColon = lowered.lastIndexOf(":");
  if (firstColon !== lastColon) {
    return null;
  }

  let hostPart = lowered;
  let port = null;
  if (firstColon !== -1) {
    hostPart = lowered.slice(0, firstColon);
    port = parsePort(lowered.slice(firstColon + 1));
    if (!port) return null;
  }

  const ipv4 = parseIpv4(hostPart);
  if (ipv4) {
    return {
      host: ipv4,
      port,
      kind: "ipv4",
      canonical: port ? `${ipv4}:${port}` : ipv4,
    };
  }

  const dns = parseDnsHostname(hostPart);
  if (!dns) return null;
  return {
    host: dns,
    port,
    kind: "dns",
    canonical: port ? `${dns}:${port}` : dns,
  };
}

export function parseAllowedHostEntry(raw) {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (!trimmed.startsWith("[") && trimmed.indexOf(":") !== trimmed.lastIndexOf(":")) {
    const ipv6 = parseIpv6Inner(trimmed);
    return ipv6 ? { host: ipv6, port: null } : null;
  }
  const parsed = parseAuthority(trimmed);
  return parsed ? { host: parsed.host, port: parsed.port } : null;
}

function parseHostList(raw) {
  if (typeof raw !== "string" || !raw.trim()) {
    return { entries: [], invalid: [] };
  }
  const entries = [];
  const invalid = [];
  for (const part of raw.split(",")) {
    const token = part.trim();
    if (!token) continue;
    const parsed = parseAllowedHostEntry(token);
    if (parsed) {
      entries.push(parsed);
    } else {
      invalid.push(token);
    }
  }
  return { entries, invalid };
}

function parseTailnetHostList(raw) {
  if (typeof raw !== "string" || !raw.trim()) {
    return { entries: [], invalid: [], hasDns: false, hasIpv4: false, hasIpv6: false, complete: false };
  }
  const entries = [];
  const invalid = [];
  let hasDns = false;
  let hasIpv4 = false;
  let hasIpv6 = false;
  for (const part of raw.split(",")) {
    const token = part.trim();
    if (!token) continue;
    if (!token.startsWith("[") && token.indexOf(":") !== token.lastIndexOf(":")) {
      const ipv6 = parseIpv6Inner(token);
      if (ipv6) {
        entries.push({ host: ipv6, port: null });
        hasIpv6 = true;
      } else {
        invalid.push(token);
      }
      continue;
    }
    const parsed = parseAuthority(token);
    if (!parsed || parsed.port !== null) {
      invalid.push(token);
      continue;
    }
    entries.push({ host: parsed.host, port: null });
    if (parsed.kind === "dns") hasDns = true;
    else if (parsed.kind === "ipv4") hasIpv4 = true;
    else if (parsed.kind === "ipv6") hasIpv6 = true;
  }
  return {
    entries,
    invalid,
    hasDns,
    hasIpv4,
    hasIpv6,
    complete: invalid.length === 0 && hasDns && hasIpv4 && hasIpv6,
  };
}

export function parseRequestTarget(rawUrl, method = "GET") {
  if (typeof rawUrl !== "string" || !rawUrl || CONTROL_OR_SPACE_CHARS.test(rawUrl)) {
    return { ok: false };
  }
  if (rawUrl === "*") {
    return (method || "").toUpperCase() === "OPTIONS"
      ? { ok: true, authority: null, normalizedPath: null }
      : { ok: false };
  }
  if (rawUrl.startsWith("/")) {
    if (rawUrl.startsWith("//") || rawUrl.startsWith("/\\")) {
      return { ok: false };
    }
    return { ok: true, authority: null, normalizedPath: null };
  }
  if (!SCHEME_PREFIX_PATTERN.test(rawUrl)) {
    return { ok: false };
  }
  const lowerPrefix = rawUrl.slice(0, 8).toLowerCase();
  let schemeLen = 0;
  if (lowerPrefix.startsWith("http://")) {
    schemeLen = 7;
  } else if (lowerPrefix.startsWith("https://")) {
    schemeLen = 8;
  } else {
    return { ok: false };
  }

  const afterScheme = rawUrl.slice(schemeLen);
  let delimiterIndex = afterScheme.length;
  for (const marker of ["/", "?", "#"]) {
    const idx = afterScheme.indexOf(marker);
    if (idx !== -1 && idx < delimiterIndex) {
      delimiterIndex = idx;
    }
  }
  const authoritySlice = afterScheme.slice(0, delimiterIndex);
  const rest = afterScheme.slice(delimiterIndex);
  if (!authoritySlice || authoritySlice.includes("\\") || authoritySlice.includes("@")) {
    return { ok: false };
  }
  const authority = parseAuthority(authoritySlice);
  if (!authority) {
    return { ok: false };
  }
  const normalizedPath = !rest
    ? "/"
    : rest.startsWith("/")
      ? rest
      : `/${rest}`;
  if (normalizedPath.startsWith("//") || normalizedPath.startsWith("/\\")) {
    return { ok: false };
  }
  return { ok: true, authority, normalizedPath };
}

export function isDesktopMode(env = process.env) {
  if ((env.TRADING_MAX_DESKTOP_SUPERVISOR_PID ?? "").trim()) {
    return true;
  }
  const tradingMaxEnv = (env.TRADING_MAX_ENV ?? "").trim().toLowerCase();
  return tradingMaxEnv === "desktop-preview" || tradingMaxEnv === "desktop-local";
}

export function isHostAllowed(parsed, entries) {
  return entries.some(
    (entry) => entry.host === parsed.host && (entry.port === null || entry.port === parsed.port),
  );
}

export function resolveHostPolicy(env = process.env) {
  const extra = parseHostList(env.TRADING_MAX_ALLOWED_HOSTS);
  const warnings = [];
  if (extra.invalid.length > 0) {
    warnings.push(
      `[host-guard] WARNING: ignoring invalid TRADING_MAX_ALLOWED_HOSTS entries: ${extra.invalid.join(", ")}`,
    );
  }

  if (isDesktopMode(env)) {
    return {
      enforced: true,
      mode: "desktop",
      entries: [...LOOPBACK_ENTRIES, ...extra.entries],
      warning: warnings.length > 0 ? warnings.join("\n") : null,
    };
  }

  const deploymentMode = (env.TRADING_MAX_DEPLOYMENT_MODE ?? "").trim().toLowerCase();
  const discoveryError = (env.TRADING_MAX_TAILNET_DISCOVERY_ERROR ?? "").trim();

  if (deploymentMode === "personal_tailnet") {
    const tailnet = parseTailnetHostList(env.TRADING_MAX_TAILNET_HOSTS);
    let failReason = discoveryError;
    if (!failReason && tailnet.invalid.length > 0) {
      failReason = `invalid tailnet entries: ${tailnet.invalid.join(", ")}`;
    } else if (!failReason && tailnet.entries.length > 0 && !tailnet.complete) {
      const missing = [];
      if (!tailnet.hasDns) missing.push("DNSName");
      if (!tailnet.hasIpv4) missing.push("IPv4");
      if (!tailnet.hasIpv6) missing.push("IPv6");
      failReason = `incomplete tailnet identity, missing ${missing.join(", ")}`;
    }

    if (failReason || !tailnet.complete) {
      const reason = failReason ? ` (${failReason})` : "";
      const aliasNote =
        extra.entries.length > 0
          ? " Extra TRADING_MAX_ALLOWED_HOSTS aliases do not override fail-open when tailnet discovery fails or is incomplete."
          : "";
      warnings.push(
        `[host-guard] WARNING: tailnet identity could not be completely determined${reason}. ` +
          "Host allowlist check is disabled (allowing all hosts) to avoid locking out remote tailnet access." +
          aliasNote,
      );
      return {
        enforced: false,
        mode: "personal_tailnet",
        entries: [...LOOPBACK_ENTRIES, ...extra.entries],
        warning: warnings.join("\n"),
      };
    }

    return {
      enforced: true,
      mode: "personal_tailnet",
      entries: [...LOOPBACK_ENTRIES, ...tailnet.entries, ...extra.entries],
      warning: warnings.length > 0 ? warnings.join("\n") : null,
    };
  }

  const tailnet = parseHostList(env.TRADING_MAX_TAILNET_HOSTS);
  if (tailnet.invalid.length > 0) {
    warnings.push(
      `[host-guard] WARNING: ignoring invalid TRADING_MAX_TAILNET_HOSTS entries: ${tailnet.invalid.join(", ")}`,
    );
  }

  return {
    enforced: true,
    mode: deploymentMode || "local",
    entries: [...LOOPBACK_ENTRIES, ...tailnet.entries, ...extra.entries],
    warning: warnings.length > 0 ? warnings.join("\n") : null,
  };
}

export function evaluateHostRequest(input) {
  const method = (input.method || "GET").toUpperCase();
  if (method === "CONNECT") {
    if (input.policy.enforced) {
      const parsedHost = parseAuthority(input.hostHeader);
      if (!parsedHost || !isHostAllowed(parsedHost, input.policy.entries)) {
        return {
          allowed: false,
          status: 403,
          code: "host_not_allowed",
          message: "Request host is not allowed",
        };
      }
      if (input.rawUrl !== undefined) {
        const targetAuthority = parseAuthority(input.rawUrl);
        if (
          !targetAuthority ||
          !isHostAllowed(targetAuthority, input.policy.entries) ||
          targetAuthority.host !== parsedHost.host ||
          targetAuthority.port !== parsedHost.port
        ) {
          return {
            allowed: false,
            status: 403,
            code: "host_not_allowed",
            message: "Request host is not allowed",
          };
        }
      }
    }
    return {
      allowed: false,
      status: 403,
      code: "connect_not_allowed",
      message: "CONNECT requests are not allowed",
    };
  }

  if (!input.policy.enforced) {
    return { allowed: true, enforced: false, normalizedPath: null };
  }

  const parsedHost = parseAuthority(input.hostHeader);
  if (!parsedHost || !isHostAllowed(parsedHost, input.policy.entries)) {
    return {
      allowed: false,
      status: 403,
      code: "host_not_allowed",
      message: "Request host is not allowed",
    };
  }

  if (input.rawUrl !== undefined) {
    const target = parseRequestTarget(input.rawUrl, method);
    if (!target.ok) {
      return {
        allowed: false,
        status: 403,
        code: "host_not_allowed",
        message: "Request host is not allowed",
      };
    }
    if (target.authority) {
      if (
        !isHostAllowed(target.authority, input.policy.entries) ||
        target.authority.host !== parsedHost.host ||
        target.authority.port !== parsedHost.port
      ) {
        return {
          allowed: false,
          status: 403,
          code: "host_not_allowed",
          message: "Request host is not allowed",
        };
      }
      return {
        allowed: true,
        enforced: true,
        normalizedPath: target.normalizedPath,
      };
    }
  }

  return { allowed: true, enforced: true, normalizedPath: null };
}
