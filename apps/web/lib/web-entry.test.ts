import { execFileSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import http from "node:http";
import net from "node:net";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { evaluateWebRequest } from "@/lib/web-entry";
import { proxy } from "@/proxy";
import {
  DUPLICATE_HEADER,
  evaluateHostRequest,
  parseAllowedHostEntry,
  parseAuthority,
  parsePort,
  parseRequestTarget,
  resolveHostPolicy,
  type HeaderValue,
} from "./web-entry-policy.mjs";
import {
  inspectRawHttpRequest,
  wrapRequestListener,
  wrapServerConnect,
  wrapServerUpgrade,
} from "../../../deploy/local/standalone-http-guard.cjs";
import {
  parseTailscaleStatusJson,
  resolveTailnetHosts,
} from "../../../deploy/macos/resolve-tailnet-hosts.mjs";

const TAILNET_DNS = "mac-mini.example.net";
const TAILNET_IPV4 = "100.64.0.10";
const TAILNET_IPV6 = "fd7a:115c:a1e0::10";

const tempRoots: string[] = [];

afterEach(() => {
  vi.unstubAllEnvs();
  while (tempRoots.length > 0) {
    const dir = tempRoots.pop();
    if (dir) rmSync(dir, { recursive: true, force: true });
  }
});

function sendRawSocketRequest(port: number, rawPayload: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ host: "127.0.0.1", port }, () => {
      socket.write(rawPayload);
    });
    const chunks: Buffer[] = [];
    socket.on("data", (chunk: Buffer) => chunks.push(chunk));
    socket.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    socket.on("error", reject);
  });
}

describe("authority and request-target parsing", () => {
  it("parses valid ports, authorities, IPv6 brackets, and trailing DNS dots", () => {
    expect(parsePort("3413")).toBe("3413");
    expect(parsePort("1")).toBe("1");
    expect(parsePort("65535")).toBe("65535");
    for (const invalid of ["0", "03413", "65536", "-1", "abc", "", null, undefined]) {
      expect(parsePort(invalid), String(invalid)).toBeNull();
    }

    expect(parseAuthority("127.0.0.1:3413")).toMatchObject({ host: "127.0.0.1", port: "3413" });
    expect(parseAuthority("localhost")).toMatchObject({ host: "localhost", port: null });
    expect(parseAuthority("LOCALHOST:3498")).toMatchObject({ host: "localhost", port: "3498" });
    expect(parseAuthority("[::1]:3413")).toMatchObject({ host: "[::1]", port: "3413" });
    expect(parseAuthority("[0:0:0:0:0:0:0:1]:3413")).toMatchObject({ host: "[::1]", port: "3413" });
    expect(parseAuthority(`${TAILNET_DNS}.`)).toMatchObject({ host: TAILNET_DNS, port: null });
    expect(parseAuthority(`${TAILNET_DNS}.:3413`)).toMatchObject({ host: TAILNET_DNS, port: "3413" });
    expect(parseAuthority(`[${TAILNET_IPV6}]:3413`)).toMatchObject({
      host: `[${TAILNET_IPV6}]`,
      port: "3413",
    });

    const invalidAuthorities: HeaderValue[] = [
      "",
      null,
      undefined,
      DUPLICATE_HEADER,
      "127.0.0.1:",
      "127.0.0.1:03413",
      "0177.0.0.1:3413",
      "2130706433",
      "0x7f000001",
      "127.0.0.1.",
      "127.0.0.1:3413, evil.example:3413",
      "user@127.0.0.1:3413",
      "127.0.0.1:3413/evil",
      TAILNET_IPV6,
      "[localhost]:3413",
      "[::1%25en0]:3413",
      `${TAILNET_DNS}..`,
    ];
    for (const bad of invalidAuthorities) {
      expect(parseAuthority(bad), String(bad)).toBeNull();
    }
  });

  it("parses allowed host entries including bare IPv6 and optional ports", () => {
    expect(parseAllowedHostEntry(`${TAILNET_DNS}.`)).toEqual({ host: TAILNET_DNS, port: null });
    expect(parseAllowedHostEntry(TAILNET_IPV4)).toEqual({ host: TAILNET_IPV4, port: null });
    expect(parseAllowedHostEntry(TAILNET_IPV6)).toEqual({ host: `[${TAILNET_IPV6}]`, port: null });
    expect(parseAllowedHostEntry(`[${TAILNET_IPV6}]:3413`)).toEqual({
      host: `[${TAILNET_IPV6}]`,
      port: "3413",
    });
    expect(parseAllowedHostEntry("extra.example.net:8443")).toEqual({
      host: "extra.example.net",
      port: "8443",
    });
    for (const invalid of ["*", "*.example.net", "http://127.0.0.1:3413", "/path", ""]) {
      expect(parseAllowedHostEntry(invalid), invalid).toBeNull();
    }
  });

  it("validates HTTP request-targets for origin-form, OPTIONS *, and absolute-URI", () => {
    expect(parseRequestTarget("/api/backend/health", "GET")).toEqual({
      ok: true,
      authority: null,
      normalizedPath: null,
    });
    expect(parseRequestTarget("*", "OPTIONS")).toEqual({
      ok: true,
      authority: null,
      normalizedPath: null,
    });
    expect(parseRequestTarget("*", "GET")).toEqual({ ok: false });
    expect(parseRequestTarget(`http://${TAILNET_DNS}.:3413/api/backend/health?x=1`, "GET")).toMatchObject({
      ok: true,
      authority: { host: TAILNET_DNS, port: "3413" },
      normalizedPath: "/api/backend/health?x=1",
    });
    expect(parseRequestTarget(`https://[${TAILNET_IPV6}]/`, "GET")).toMatchObject({
      ok: true,
      authority: { host: `[${TAILNET_IPV6}]`, port: null },
      normalizedPath: "/",
    });

    for (const bad of [
      "//attacker.example/api/backend/health",
      "/\\attacker.example/api/backend/health",
      "http://127.0.0.1:3413//attacker.example",
      "http://user@127.0.0.1:3413/",
      "ftp://127.0.0.1:3413/",
      "relative-path",
      "",
    ]) {
      expect(parseRequestTarget(bad, "GET"), bad).toEqual({ ok: false });
    }
  });
});

describe("host allowlist policy and fail-open behavior", () => {
  it("allows loopback, tailnet DNS/IPv4/IPv6, and TRADING_MAX_ALLOWED_HOSTS while rejecting foreign hosts", () => {
    const policy = resolveHostPolicy({
      TRADING_MAX_DEPLOYMENT_MODE: "personal_tailnet",
      TRADING_MAX_TAILNET_HOSTS: `${TAILNET_DNS}.,${TAILNET_IPV4},${TAILNET_IPV6}`,
      TRADING_MAX_ALLOWED_HOSTS: "alias.example.net,pinned.example.net:8443",
    });
    expect(policy.enforced).toBe(true);
    expect(policy.warning).toBeNull();

    const allowedHosts = [
      "localhost",
      "localhost:3413",
      "localhost:9999",
      "127.0.0.1",
      "127.0.0.1:3413",
      "127.0.0.1:43210",
      "[::1]",
      "[::1]:3413",
      "[0:0:0:0:0:0:0:1]:3413",
      TAILNET_DNS,
      `${TAILNET_DNS}.`,
      `${TAILNET_DNS}:3413`,
      `${TAILNET_DNS}.:3413`,
      `${TAILNET_DNS}:443`,
      TAILNET_IPV4,
      `${TAILNET_IPV4}:3413`,
      `[${TAILNET_IPV6}]`,
      `[${TAILNET_IPV6}]:3413`,
      "[FD7A:115C:A1E0:0:0:0:0:10]:3413",
      "alias.example.net",
      "alias.example.net:3413",
      "pinned.example.net:8443",
    ];
    for (const host of allowedHosts) {
      for (const method of ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]) {
        const decision = evaluateHostRequest({ method, hostHeader: host, policy });
        expect(decision.allowed, `${method} ${host}`).toBe(true);
      }
    }

    const rejectedHosts: HeaderValue[] = [
      "attacker.example",
      "attacker.example:3413",
      `${TAILNET_DNS}.attacker.example:3413`,
      "100.64.0.11:3413",
      "[fd7a:115c:a1e0::11]:3413",
      "pinned.example.net",
      "pinned.example.net:3413",
      "",
      null,
      DUPLICATE_HEADER,
    ];
    for (const host of rejectedHosts) {
      for (const method of ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]) {
        const decision = evaluateHostRequest({ method, hostHeader: host, policy });
        expect(decision, `${method} ${String(host)}`).toMatchObject({
          allowed: false,
          status: 403,
          code: "host_not_allowed",
        });
      }
    }
    const connectAllowed = evaluateHostRequest({
      method: "CONNECT",
      rawUrl: `127.0.0.1:3413`,
      hostHeader: "127.0.0.1:3413",
      policy,
    });
    expect(connectAllowed).toMatchObject({
      allowed: false,
      status: 403,
      code: "connect_not_allowed",
    });

    const connectForged = evaluateHostRequest({
      method: "CONNECT",
      rawUrl: "attacker.example:443",
      hostHeader: "attacker.example:443",
      policy,
    });
    expect(connectForged).toMatchObject({
      allowed: false,
      status: 403,
      code: "host_not_allowed",
    });
  });

  it("logs a clear warning and allows all hosts when personal_tailnet discovery fails or is incomplete, with or without TRADING_MAX_ALLOWED_HOSTS", () => {
    for (const extraHosts of [undefined, "alias.example.net"]) {
      const env = {
        TRADING_MAX_DEPLOYMENT_MODE: "personal_tailnet",
        TRADING_MAX_TAILNET_DISCOVERY_ERROR: "tailscale BackendState is Starting",
        ...(extraHosts ? { TRADING_MAX_ALLOWED_HOSTS: extraHosts } : {}),
      };
      const policy = resolveHostPolicy(env);
      expect(policy.enforced).toBe(false);
      expect(policy.warning).toContain("tailnet identity could not be completely determined");
      expect(policy.warning).toContain("tailscale BackendState is Starting");

      for (const host of [
        TAILNET_DNS,
        `${TAILNET_IPV4}:3413`,
        `[${TAILNET_IPV6}]:3413`,
        "alias.example.net",
        "phone-via-unknown-host.example",
      ]) {
        const decision = evaluateHostRequest({ method: "GET", hostHeader: host, policy });
        expect(decision, `${String(extraHosts)} -> ${host}`).toEqual({
          allowed: true,
          enforced: false,
          normalizedPath: null,
        });
      }

      expect(
        evaluateHostRequest({
          method: "CONNECT",
          rawUrl: "attacker.example:443",
          hostHeader: "attacker.example:443",
          policy,
        }),
      ).toMatchObject({ allowed: false, status: 403, code: "connect_not_allowed" });
    }

    for (const incompleteTailnet of [
      TAILNET_DNS,
      `${TAILNET_IPV4},${TAILNET_IPV6}`,
      `${TAILNET_DNS},${TAILNET_IPV6}`,
      `${TAILNET_DNS},${TAILNET_IPV4}`,
      `${TAILNET_DNS},${TAILNET_IPV4},${TAILNET_IPV6},not-an-entry!`,
    ]) {
      const policy = resolveHostPolicy({
        TRADING_MAX_DEPLOYMENT_MODE: "personal_tailnet",
        TRADING_MAX_TAILNET_HOSTS: incompleteTailnet,
        TRADING_MAX_ALLOWED_HOSTS: "alias.example.net",
      });
      expect(policy.enforced, incompleteTailnet).toBe(false);
      expect(policy.warning, incompleteTailnet).toContain("WARNING:");
      expect(
        evaluateHostRequest({ method: "GET", hostHeader: "phone-via-unknown-host.example", policy }),
      ).toEqual({ allowed: true, enforced: false, normalizedPath: null });
    }

    const warn = vi.fn();
    vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
    vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "tailscale CLI not found");
    vi.stubEnv("TRADING_MAX_ALLOWED_HOSTS", "alias.example.net");
    const decision = evaluateWebRequest(
      new Request("http://127.0.0.1:3413/api/backend/health", {
        headers: { Host: `${TAILNET_IPV4}:3413` },
      }),
      { onWarning: warn },
    );
    expect(decision).toEqual({ allowed: true, enforced: false, normalizedPath: null });
    expect(warn).toHaveBeenCalledOnce();
  });

  it("keeps local workstation mode strictly enforced on loopback", () => {
    const policy = resolveHostPolicy({ TRADING_MAX_DEPLOYMENT_MODE: "local_workstation" });
    expect(policy.enforced).toBe(true);
    expect(evaluateHostRequest({ hostHeader: "127.0.0.1:3498", policy }).allowed).toBe(true);
    expect(evaluateHostRequest({ hostHeader: "localhost:3498", policy }).allowed).toBe(true);
    expect(evaluateHostRequest({ hostHeader: "[::1]:3498", policy }).allowed).toBe(true);
    expect(evaluateHostRequest({ hostHeader: "attacker.example:3498", policy })).toMatchObject({
      allowed: false,
      status: 403,
    });
  });
});

describe("Next.js proxy and standalone HTTP guard", () => {
  it("returns 403 JSON (and empty body for HEAD) from proxy for forged hosts", async () => {
    vi.stubEnv("PORT", "3413");
    vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
    vi.stubEnv("TRADING_MAX_TAILNET_HOSTS", `${TAILNET_DNS}.,${TAILNET_IPV4},${TAILNET_IPV6}`);

    for (const host of [TAILNET_DNS, `${TAILNET_DNS}.:3413`, `${TAILNET_IPV4}:3413`, `[${TAILNET_IPV6}]:3413`, "localhost:3413", "127.0.0.1:3413"]) {
      const ok = proxy(
        new NextRequest("http://127.0.0.1:3413/api/backend/dashboard/lens/overview", {
          method: "GET",
          headers: { Host: host },
        }),
      );
      expect(ok.status, host).toBe(200);
    }

    const forgedGet = proxy(
      new NextRequest("http://127.0.0.1:3413/api/backend/dashboard/lens/overview", {
        method: "GET",
        headers: { Host: "attacker.example:3413", "Sec-Fetch-Site": "same-origin" },
      }),
    );
    expect(forgedGet.status).toBe(403);
    expect(await forgedGet.json()).toMatchObject({ detail: { code: "host_not_allowed" } });

    const forgedHead = proxy(
      new NextRequest("http://127.0.0.1:3413/", {
        method: "HEAD",
        headers: { Host: "attacker.example:3413" },
      }),
    );
    expect(forgedHead.status).toBe(403);
    expect(await forgedHead.text()).toBe("");
  });

  it("limits writes before Next clones the stream and replays accepted chunks", async () => {
    const downstream = vi.fn();
    const server = http.createServer(wrapRequestListener((req, res) => {
      downstream();
      const chunks: Buffer[] = [];
      req.on("data", (chunk: Buffer) => chunks.push(chunk));
      req.on("end", () => res.end(Buffer.concat(chunks)));
    }));
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = (server.address() as AddressInfo).port;
    const head = "POST /api/browser-events HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n";
    try {
      expect(await sendRawSocketRequest(port, head + "Content-Length: 513\r\n\r\n")).toContain("413");
      const chunked = head + "Transfer-Encoding: chunked\r\n\r\n200\r\n" + "x".repeat(512) + "\r\n";
      expect(await sendRawSocketRequest(port, chunked + "1\r\ny\r\n")).toContain("413");
      expect(downstream).not.toHaveBeenCalled();
      expect(await sendRawSocketRequest(port, chunked + "0\r\n\r\n")).toContain("x".repeat(512));
      const large = "a".repeat(1_000_000);
      const settings = head.replace("browser-events", "backend/settings/assistant");
      const upload = settings + "Transfer-Encoding: chunked\r\n\r\nf4240\r\n" + large + "\r\n0\r\n\r\n";
      expect((await sendRawSocketRequest(port, upload)).endsWith(large)).toBe(true);
      expect(downstream).toHaveBeenCalledTimes(2);
    } finally {
      server.close();
    }
  });

  it("blocks forged Host, duplicate Host headers, and disallowed absolute-URI authorities at the raw HTTP boundary", async () => {
    vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
    vi.stubEnv("TRADING_MAX_TAILNET_HOSTS", `${TAILNET_DNS}.,${TAILNET_IPV4},${TAILNET_IPV6}`);

    let downstreamHits = 0;
    const server = wrapServerConnect(
      wrapServerUpgrade(
        http.createServer(
          wrapRequestListener((req, res) => {
            downstreamHits += 1;
            res.writeHead(200, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ url: req.url, host: req.headers.host }));
          }),
        ),
      ),
    );
    server.on("upgrade", (_req, socket) => {
      downstreamHits += 1;
      socket.end("HTTP/1.1 101 Switching Protocols\r\n\r\n");
    });
    server.on("connect", (_req, socket) => {
      downstreamHits += 1;
      socket.end("HTTP/1.1 200 Connection Established\r\n\r\n");
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = (server.address() as AddressInfo).port;

    try {
      const evilAbs = await sendRawSocketRequest(
        port,
        `GET http://attacker.example:${port}/api/backend/health HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nConnection: close\r\n\r\n`,
      );
      expect(evilAbs).toContain("HTTP/1.1 403 Forbidden");
      expect(evilAbs).toContain("host_not_allowed");

      const dupHost = await sendRawSocketRequest(
        port,
        `GET /api/backend/health HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nHost: attacker.example:${port}\r\nConnection: close\r\n\r\n`,
      );
      expect(dupHost).toContain("HTTP/1.1 403 Forbidden");

      const protoRel = await sendRawSocketRequest(
        port,
        `GET //attacker.example/api/backend/health HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nConnection: close\r\n\r\n`,
      );
      expect(protoRel).toContain("HTTP/1.1 403 Forbidden");

      const forgedUpgrade = await sendRawSocketRequest(
        port,
        `GET /_next/webpack-hmr HTTP/1.1\r\nHost: attacker.example:${port}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: synthetic-key\r\n\r\n`,
      );
      expect(forgedUpgrade).toContain("HTTP/1.1 403 Forbidden");

      const forgedConnect = await sendRawSocketRequest(
        port,
        "CONNECT attacker.example:443 HTTP/1.1\r\nHost: attacker.example:443\r\n\r\n",
      );
      expect(forgedConnect).toContain("HTTP/1.1 403 Forbidden");
      expect(forgedConnect).toContain("host_not_allowed");

      const spoofedConnect = await sendRawSocketRequest(
        port,
        `CONNECT attacker.example:443 HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\n\r\n`,
      );
      expect(spoofedConnect).toContain("HTTP/1.1 403 Forbidden");
      expect(spoofedConnect).toContain("host_not_allowed");

      const allowedHostConnect = await sendRawSocketRequest(
        port,
        `CONNECT 127.0.0.1:${port} HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\n\r\n`,
      );
      expect(allowedHostConnect).toContain("HTTP/1.1 403 Forbidden");
      expect(allowedHostConnect).toContain("connect_not_allowed");

      const tailnetHostConnect = await sendRawSocketRequest(
        port,
        `CONNECT ${TAILNET_DNS}:${port} HTTP/1.1\r\nHost: ${TAILNET_DNS}:${port}\r\n\r\n`,
      );
      expect(tailnetHostConnect).toContain("HTTP/1.1 403 Forbidden");
      expect(tailnetHostConnect).toContain("connect_not_allowed");

      expect(downstreamHits).toBe(0);

      vi.stubEnv("TRADING_MAX_TAILNET_HOSTS", "");
      vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "tailscale BackendState is Starting");
      const failOpenConnect = await sendRawSocketRequest(
        port,
        "CONNECT attacker.example:443 HTTP/1.1\r\nHost: attacker.example:443\r\n\r\n",
      );
      expect(failOpenConnect).toContain("HTTP/1.1 403 Forbidden");
      expect(failOpenConnect).toContain("connect_not_allowed");
      expect(downstreamHits).toBe(0);
      vi.stubEnv("TRADING_MAX_TAILNET_HOSTS", `${TAILNET_DNS}.,${TAILNET_IPV4},${TAILNET_IPV6}`);
      vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "");

      const allowedAbs = await sendRawSocketRequest(
        port,
        `GET http://${TAILNET_DNS}.:${port}/api/backend/health HTTP/1.1\r\nHost: ${TAILNET_DNS}:${port}\r\nConnection: close\r\n\r\n`,
      );
      expect(allowedAbs).toContain("HTTP/1.1 200 OK");
      expect(allowedAbs).toContain('"/api/backend/health"');

      expect(
        inspectRawHttpRequest(
          { method: "PUT", url: "/api/backend/settings/assistant", rawHeaders: ["Host", "attacker.example:3413"] },
          { TRADING_MAX_DEPLOYMENT_MODE: "local_workstation" },
        ),
      ).toMatchObject({ allowed: false, status: 403 });
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });
});

describe("tailscale status derivation and run-web.sh integration", () => {
  it("requires Running state and complete, valid DNSName + IPv4 + IPv6", () => {
    const parsed = parseTailscaleStatusJson(
      JSON.stringify({
        BackendState: "Running",
        Self: {
          DNSName: `${TAILNET_DNS}.`,
          TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6],
        },
      }),
    );
    expect(parsed).toEqual({
      hosts: [TAILNET_DNS, TAILNET_IPV4, `[${TAILNET_IPV6}]`],
      error: null,
    });

    for (const nonRunning of ["Stopped", "Starting", "NeedsLogin"]) {
      expect(
        parseTailscaleStatusJson(
          JSON.stringify({
            BackendState: nonRunning,
            Self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
          }),
        ),
      ).toMatchObject({ hosts: [], error: expect.stringContaining(nonRunning) });
    }
    expect(
      parseTailscaleStatusJson(
        JSON.stringify({
          Self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        }),
      ),
    ).toMatchObject({ hosts: [], error: expect.stringContaining("BackendState") });

    const incompleteCases: Array<{ label: string; self: Record<string, unknown>; expectedError: string }> = [
      {
        label: "DNS only (no TailscaleIPs)",
        self: { DNSName: `${TAILNET_DNS}.` },
        expectedError: "Self.TailscaleIPs",
      },
      {
        label: "DNS only (empty TailscaleIPs)",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [] },
        expectedError: "IPv4",
      },
      {
        label: "IPs only (missing DNSName)",
        self: { TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        expectedError: "Self.DNSName",
      },
      {
        label: "IPs only (empty DNSName)",
        self: { DNSName: "", TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        expectedError: "Self.DNSName",
      },
      {
        label: "IPv4 missing",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV6] },
        expectedError: "IPv4",
      },
      {
        label: "IPv6 missing",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4] },
        expectedError: "IPv6",
      },
      {
        label: "invalid DNSName (IP literal)",
        self: { DNSName: TAILNET_IPV4, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        expectedError: "invalid Self.DNSName",
      },
      {
        label: "invalid DNSName (host:port)",
        self: { DNSName: `${TAILNET_DNS}:3413`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        expectedError: "invalid Self.DNSName",
      },
      {
        label: "invalid entry inside TailscaleIPs",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6, "not-an-ip"] },
        expectedError: "invalid Self.TailscaleIPs",
      },
    ];
    for (const item of incompleteCases) {
      const result = parseTailscaleStatusJson(
        JSON.stringify({ BackendState: "Running", Self: item.self }),
      );
      expect(result.hosts, item.label).toEqual([]);
      expect(result.error, item.label).toContain(item.expectedError);
    }

    expect(parseTailscaleStatusJson("not-json")).toMatchObject({
      hosts: [],
      error: expect.stringContaining("invalid JSON"),
    });

    const missingBin = resolveTailnetHosts({
      env: { TRADING_MAX_TAILSCALE_BINARY: "/nonexistent/tailscale-cli" },
    });
    expect(missingBin).toMatchObject({
      hosts: [],
      error: expect.stringContaining("TRADING_MAX_TAILSCALE_BINARY"),
    });
  });

  it.skipIf(!existsSync("/bin/zsh"))("enforces complete discovery and fails open on Starting, missing CLI, or incomplete status (with and without aliases) in deploy/macos/run-web.sh", () => {
    const root = mkdtempSync(path.join(tmpdir(), "tm-run-web-"));
    tempRoots.push(root);
    const serviceRelease = path.join(root, "service", "releases", "r1");
    const serviceApp = path.join(root, "service", "app");
    const stateRoot = path.join(root, "state");
    mkdirSync(path.join(serviceRelease, "deploy", "macos"), { recursive: true });
    mkdirSync(path.join(serviceRelease, "apps", "web", "lib"), { recursive: true });
    mkdirSync(path.join(serviceRelease, "apps", "web", ".next", "standalone"), { recursive: true });
    mkdirSync(path.join(serviceRelease, ".node-runtime"), { recursive: true });
    mkdirSync(path.join(stateRoot, "secrets"), { recursive: true });
    execFileSync("ln", ["-s", serviceRelease, serviceApp]);

    const repoRoot = path.resolve(process.cwd(), "../..");
    execFileSync("cp", [path.join(repoRoot, "deploy/macos/run-web.sh"), path.join(serviceApp, "deploy/macos/run-web.sh")]);
    execFileSync("cp", [path.join(repoRoot, "deploy/macos/resolve-tailnet-hosts.mjs"), path.join(serviceApp, "deploy/macos/resolve-tailnet-hosts.mjs")]);
    execFileSync("cp", [path.join(repoRoot, "apps/web/lib/web-entry-policy.mjs"), path.join(serviceApp, "apps/web/lib/web-entry-policy.mjs")]);
    execFileSync("cp", [path.join(repoRoot, "apps/web/lib/web-entry-policy.mjs"), path.join(serviceApp, "apps/web/.next/standalone/web-entry-policy.mjs")]);
    execFileSync("cp", [path.join(repoRoot, "deploy/local/standalone-http-guard.cjs"), path.join(serviceApp, "apps/web/.next/standalone/standalone-http-guard.cjs")]);
    chmodSync(path.join(serviceApp, "deploy/macos/run-web.sh"), 0o755);

    execFileSync("ln", ["-s", process.execPath, path.join(serviceApp, ".node-runtime", "node")]);
    writeFileSync(
      path.join(serviceApp, "apps/web/.next/standalone/server.js"),
      `
require("node:assert/strict").equal(process.env.PORTFOLIO_BACKEND_TOKEN, "synthetic-secret");
const http = require("node:http");
const net = require("node:net");
const warnings = [];
const origWarn = console.warn;
console.warn = (...args) => warnings.push(args.join(" "));
require("./standalone-http-guard.cjs").installStandaloneHttpGuard();
const { resolveHostPolicy } = require("./web-entry-policy.mjs");
const policy = resolveHostPolicy(process.env);
let connectHits = 0;
const server = http.createServer((req, res) => {
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ ok: true }));
});
server.on("connect", (_req, socket) => {
  connectHits += 1;
  socket.end("HTTP/1.1 200 Connection Established\\r\\n\\r\\n");
});
function request(port, hostHeader) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: "127.0.0.1", port, path: "/api/backend/health", method: "GET", headers: { Host: hostHeader } }, (res) => {
      res.resume();
      res.on("end", () => resolve(res.statusCode));
    });
    req.on("error", reject);
    req.end();
  });
}
function rawConnect(port, target, hostHeader) {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ host: "127.0.0.1", port }, () => {
      socket.write(\`CONNECT \${target} HTTP/1.1\\r\\nHost: \${hostHeader}\\r\\n\\r\\n\`);
    });
    const chunks = [];
    socket.on("data", (c) => chunks.push(c));
    socket.on("end", () => resolve(Buffer.concat(chunks).toString("utf8").split("\\r\\n")[0]));
    socket.on("error", reject);
  });
}
server.listen(0, "127.0.0.1", async () => {
  const port = server.address().port;
  const statuses = {};
  for (const h of [
    "${TAILNET_DNS}",
    "${TAILNET_IPV4}:3413",
    "[${TAILNET_IPV6}]:3413",
    "alias.example.net",
    "unknown-phone-host.example",
  ]) {
    statuses[h] = await request(port, h);
  }
  const connectStatus = await rawConnect(port, "127.0.0.1:443", "127.0.0.1:443");
  console.warn = origWarn;
  process.stdout.write(JSON.stringify({
    mode: process.env.TRADING_MAX_DEPLOYMENT_MODE,
    tailnet: process.env.TRADING_MAX_TAILNET_HOSTS ?? null,
    err: process.env.TRADING_MAX_TAILNET_DISCOVERY_ERROR ?? null,
    enforced: policy.enforced,
    warnings,
    statuses,
    connectStatus,
    connectHits,
  }) + "\\n");
  server.close();
});
`,
    );

    const mockTailscale = path.join(root, "mock-tailscale");
    const statusJsonPath = path.join(root, "mock-status.json");
    writeFileSync(
      mockTailscale,
      `#!/bin/sh\nif [ "$1" = "status" ] && [ "$2" = "--json" ]; then\n  cat "${statusJsonPath}"\n  exit 0\nfi\nexit 1\n`,
    );
    chmodSync(mockTailscale, 0o755);

    const runCase = (options: {
      extraAliases?: string;
      statusJson?: Record<string, unknown>;
      tailscaleBin?: string;
      apiTokenOnly?: boolean;
    }) => {
      const envLines = [
        "TRADING_MAX_DEPLOYMENT_MODE='personal_tailnet'",
        options.apiTokenOnly
          ? "TRADING_MAX_API_TOKEN='synthetic-secret'"
          : "PORTFOLIO_BACKEND_TOKEN='synthetic-secret'",
      ];
      if (options.extraAliases) {
        envLines.push(`TRADING_MAX_ALLOWED_HOSTS='${options.extraAliases}'`);
      }
      writeFileSync(path.join(stateRoot, "secrets/trading_max.env"), `${envLines.join("\n")}\n`);
      if (options.statusJson) {
        writeFileSync(statusJsonPath, JSON.stringify(options.statusJson));
      }
      const stdout = execFileSync("/bin/zsh", [path.join(serviceApp, "deploy/macos/run-web.sh")], {
        encoding: "utf8",
        stdio: "pipe",
        env: {
          NODE_ENV: "production",
          HOME: root,
          TRADING_MAX_SERVICE_ROOT: path.join(root, "service"),
          TRADING_MAX_STATE_ROOT: stateRoot,
          TRADING_MAX_TAILSCALE_BINARY: options.tailscaleBin ?? mockTailscale,
        },
      });
      return JSON.parse(stdout.trim()) as {
        mode: string;
        tailnet: string | null;
        err: string | null;
        enforced: boolean;
        warnings: string[];
        statuses: Record<string, number>;
        connectStatus: string;
        connectHits: number;
      };
    };

    const completeOut = runCase({
      extraAliases: "alias.example.net",
      statusJson: {
        BackendState: "Running",
        Self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
      },
    });
    expect(completeOut).toMatchObject({
      mode: "personal_tailnet",
      tailnet: `${TAILNET_DNS},${TAILNET_IPV4},[${TAILNET_IPV6}]`,
      err: null,
      enforced: true,
      warnings: [],
      statuses: {
        [TAILNET_DNS]: 200,
        [`${TAILNET_IPV4}:3413`]: 200,
        [`[${TAILNET_IPV6}]:3413`]: 200,
        "alias.example.net": 200,
        "unknown-phone-host.example": 403,
      },
      connectStatus: "HTTP/1.1 403 Forbidden",
      connectHits: 0,
    });

    for (const extraAliases of [undefined, "alias.example.net"]) {
      const startingOut = runCase({
        extraAliases,
        statusJson: {
          BackendState: "Starting",
          Self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        },
      });
      expect(startingOut.tailnet).toBeNull();
      expect(startingOut.err).toContain("Starting");
      expect(startingOut.enforced).toBe(false);
      expect(startingOut.warnings.join("\n")).toContain("[host-guard] WARNING:");
      expect(startingOut.statuses).toEqual({
        [TAILNET_DNS]: 200,
        [`${TAILNET_IPV4}:3413`]: 200,
        [`[${TAILNET_IPV6}]:3413`]: 200,
        "alias.example.net": 200,
        "unknown-phone-host.example": 200,
      });
      expect(startingOut.connectStatus).toBe("HTTP/1.1 403 Forbidden");
      expect(startingOut.connectHits).toBe(0);

      const missingCliOut = runCase({
        extraAliases,
        tailscaleBin: path.join(root, "missing-tailscale"),
      });
      expect(missingCliOut.tailnet).toBeNull();
      expect(missingCliOut.err).toBe("TRADING_MAX_TAILSCALE_BINARY is not executable");
      expect(missingCliOut.enforced).toBe(false);
      expect(missingCliOut.warnings.join("\n")).toContain("[host-guard] WARNING:");
      expect(missingCliOut.statuses[TAILNET_DNS]).toBe(200);
      expect(missingCliOut.statuses[`${TAILNET_IPV4}:3413`]).toBe(200);
      expect(missingCliOut.statuses[`[${TAILNET_IPV6}]:3413`]).toBe(200);
      expect(missingCliOut.statuses["unknown-phone-host.example"]).toBe(200);
      expect(missingCliOut.connectStatus).toBe("HTTP/1.1 403 Forbidden");
      expect(missingCliOut.connectHits).toBe(0);
    }

    const incompleteStartupCases: Array<{
      label: string;
      self: Record<string, unknown>;
      expectedErr: string;
      extraAliases?: string;
    }> = [
      {
        label: "DNS only",
        self: { DNSName: `${TAILNET_DNS}.` },
        expectedErr: "Self.TailscaleIPs",
      },
      {
        label: "IPs only",
        self: { TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6] },
        expectedErr: "Self.DNSName",
      },
      {
        label: "IPv4 missing",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV6] },
        expectedErr: "IPv4",
      },
      {
        label: "IPv6 missing",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4] },
        expectedErr: "IPv6",
        extraAliases: "alias.example.net",
      },
      {
        label: "invalid IP alongside valid fields",
        self: { DNSName: `${TAILNET_DNS}.`, TailscaleIPs: [TAILNET_IPV4, TAILNET_IPV6, "bad-ip"] },
        expectedErr: "invalid Self.TailscaleIPs",
        extraAliases: "alias.example.net",
      },
    ];
    for (const item of incompleteStartupCases) {
      const out = runCase({
        extraAliases: item.extraAliases,
        statusJson: { BackendState: "Running", Self: item.self },
      });
      expect(out.tailnet, item.label).toBeNull();
      expect(out.err, item.label).toContain(item.expectedErr);
      expect(out.enforced, item.label).toBe(false);
      expect(out.warnings.join("\n"), item.label).toContain("[host-guard] WARNING:");
      expect(out.statuses, item.label).toEqual({
        [TAILNET_DNS]: 200,
        [`${TAILNET_IPV4}:3413`]: 200,
        [`[${TAILNET_IPV6}]:3413`]: 200,
        "alias.example.net": 200,
        "unknown-phone-host.example": 200,
      });
      expect(out.connectStatus, item.label).toBe("HTTP/1.1 403 Forbidden");
      expect(out.connectHits, item.label).toBe(0);
    }

    expect(() => runCase({ apiTokenOnly: true })).toThrow("PORTFOLIO_BACKEND_TOKEN");
    rmSync(path.join(serviceApp, ".node-runtime", "node"));
    expect(() => runCase({})).toThrow(".node-runtime/node");
  });
});
