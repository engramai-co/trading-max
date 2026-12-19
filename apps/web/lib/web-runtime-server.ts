import "server-only";

import { randomUUID } from "node:crypto";
import {
  lstatSync,
  mkdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { PHASE_PRODUCTION_BUILD } from "next/constants";

import { webComponentRuntimeStatus } from "@/lib/health-server";
import { resolveHostPolicy } from "@/lib/web-entry-policy.mjs";

const WEB_RUNTIME_FILENAME = "web-runtime.json";
const HEARTBEAT_INTERVAL_MS = 30_000;

let telemetryStarted = false;
let cleanupWarningIssued = false;

function isSymlinkPath(targetPath: string): boolean {
  try {
    return lstatSync(targetPath).isSymbolicLink();
  } catch {
    return false;
  }
}

function resolveStateRoot(): string | null {
  const configured = process.env.TRADING_MAX_STATE_ROOT?.trim();
  return configured ? path.resolve(configured) : null;
}

function matchesOwnRecord(
  filePath: string,
  pid: number,
  startedAt: string | null | undefined,
): boolean {
  try {
    if (isSymlinkPath(filePath)) return false;
    const existing = JSON.parse(readFileSync(filePath, "utf8")) as {
      pid?: unknown;
      started_at?: unknown;
    };
    return existing?.pid === pid && existing?.started_at === (startedAt ?? null);
  } catch {
    return false;
  }
}

function writeWebRuntimeFile(
  filePath: string,
  payload: Record<string, unknown>,
): void {
  const runtimeDir = path.dirname(filePath);
  if (isSymlinkPath(runtimeDir) || isSymlinkPath(filePath)) {
    return;
  }
  mkdirSync(runtimeDir, { recursive: true, mode: 0o700 });
  if (isSymlinkPath(runtimeDir) || isSymlinkPath(filePath)) {
    return;
  }
  const tempPath = path.join(runtimeDir, `.pending-web-${randomUUID()}.tmp`);
  try {
    writeFileSync(tempPath, JSON.stringify(payload), {
      encoding: "utf8",
      mode: 0o600,
    });
    renameSync(tempPath, filePath);
  } catch (publishError) {
    try {
      unlinkSync(tempPath);
    } catch (error) {
      if ((error as NodeJS.ErrnoException)?.code !== "ENOENT" && !cleanupWarningIssued) {
        cleanupWarningIssued = true;
        console.warn("Web runtime cleanup failed. Check runtime/.pending-web-*.tmp");
      }
    }
    throw publishError;
  }
}

export function startWebRuntimeTelemetry(): void {
  if (telemetryStarted) return;
  if (process.env.NEXT_PHASE === PHASE_PRODUCTION_BUILD) return;

  const dataRoot = resolveStateRoot();
  const status = webComponentRuntimeStatus();
  if (!dataRoot || !status) return;

  telemetryStarted = true;
  const filePath = path.join(dataRoot, "runtime", WEB_RUNTIME_FILENAME);
  const host = os.hostname();
  const pid = process.pid;
  let stopped = false;

  const publish = (state: "running" | "stopped") => {
    try {
      if (state === "stopped" && !matchesOwnRecord(filePath, pid, status.startedAt)) {
        return;
      }
      const hostPolicy = resolveHostPolicy(process.env);
      writeWebRuntimeFile(filePath, {
        schema: 1,
        status: state,
        pid,
        host,
        started_at: status.startedAt ?? null,
        last_seen_at: new Date().toISOString(),
        version: status.version ?? null,
        git_commit: status.gitCommit ?? null,
        build_time: status.buildTime ?? null,
        build_id: status.buildId ?? null,
        host_guard: hostPolicy.enforced ? "ok" : "degraded",
      });
    } catch {}
  };

  publish("running");
  const timer = setInterval(() => {
    if (!stopped) publish("running");
  }, HEARTBEAT_INTERVAL_MS);
  timer.unref();

  const markStopped = () => {
    if (stopped) return;
    stopped = true;
    clearInterval(timer);
    publish("stopped");
  };

  process.once("SIGTERM", markStopped);
  process.once("SIGINT", markStopped);
  process.once("exit", markStopped);
}
