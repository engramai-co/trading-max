import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import type { NextConfig } from "next";
import { PHASE_DEVELOPMENT_SERVER, PHASE_PRODUCTION_BUILD } from "next/constants";
import { securityHeaders } from "./lib/security-headers";

function readPackageVersion(): string {
  try {
    const pkg = JSON.parse(readFileSync(path.join(process.cwd(), "package.json"), "utf-8")) as {
      version?: unknown;
    };
    return typeof pkg.version === "string" ? pkg.version.trim() : "";
  } catch {
    return "";
  }
}

function readBuildTimeMetadata(): {
  version: string;
  gitCommit: string;
  buildTime: string;
} {
  const packageVersion = readPackageVersion();

  let stamped: Record<string, unknown> = {};
  for (const candidate of [
    path.join(process.cwd(), ".build-info.json"),
    path.join(process.cwd(), "..", "..", ".build-info.json"),
  ]) {
    try {
      const parsed = JSON.parse(readFileSync(candidate, "utf-8")) as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        stamped = parsed as Record<string, unknown>;
        break;
      }
    } catch {
      // Optional stamped metadata from release builds.
    }
  }

  const stampedVersion = typeof stamped.version === "string" ? stamped.version.trim() : "";
  const stampedCommit =
    typeof stamped.git_commit === "string"
      ? stamped.git_commit.trim()
      : typeof stamped.source_revision === "string"
        ? stamped.source_revision.trim()
        : "";
  const stampedTime = typeof stamped.build_time === "string" ? stamped.build_time.trim() : "";
  const hasStamp = Boolean(stampedVersion || stampedCommit || stampedTime);

  let gitCommit = hasStamp
    ? stampedCommit
    : process.env.TRADING_MAX_BUILD_COMMIT?.trim() || "";
  if (!hasStamp && !gitCommit) {
    try {
      gitCommit = execFileSync("git", ["rev-parse", "HEAD"], {
        cwd: process.cwd(),
        encoding: "utf-8",
        stdio: ["ignore", "pipe", "ignore"],
      }).trim();
    } catch {
      gitCommit = "";
    }
  }

  return {
    version: hasStamp
      ? stampedVersion || packageVersion
      : process.env.TRADING_MAX_BUILD_VERSION?.trim() || packageVersion,
    gitCommit,
    buildTime: hasStamp
      ? stampedTime || new Date().toISOString().replace(/\.\d{3}Z$/, "Z")
      : process.env.TRADING_MAX_BUILD_TIME?.trim() ||
        new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
  };
}

export default function nextConfig(phase: string): NextConfig {
  // Config is evaluated once per build; reuse this exact marker for BUILD_ID
  // and the bundles. Standalone startup uses the serialized build config.
  const isBuild = phase === PHASE_PRODUCTION_BUILD;
  const isDev = phase === PHASE_DEVELOPMENT_SERVER;
  const buildId = isBuild ? randomUUID() : "";
  const buildMetadata = isBuild ? readBuildTimeMetadata() : { version: "", gitCommit: "", buildTime: "" };
  const devVersion = isDev ? readPackageVersion() : "";
  return {
    agentRules: false,
    // Overview is the cold entry. Keep its shared dependencies together when
    // optional chat and chart features introduce additional async chunks.
    experimental: { turbopackChunking: { minChunkSize: 100_000 } },
    allowedDevOrigins: ["127.0.0.1"],
    env: {
      NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID: buildId,
      NEXT_PUBLIC_TRADING_MAX_WEB_VERSION: buildMetadata.version || devVersion,
      NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT: buildMetadata.gitCommit,
      NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME: buildMetadata.buildTime,
    },
    generateBuildId: () => buildId || null,
    headers: async () => [
      {
        source: "/:path*",
        headers: securityHeaders(isDev),
      },
    ],
    output: "standalone",
    poweredByHeader: false,
  };
}
