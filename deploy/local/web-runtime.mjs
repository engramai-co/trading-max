import { createHash, randomUUID } from "node:crypto";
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

const WEB_RUNTIME_FILENAME = "web-runtime.json";
const HEARTBEAT_INTERVAL_MS = 30_000;

let cleanupWarningIssued = false;

function isSymlinkPath(targetPath) {
  try {
    return lstatSync(targetPath).isSymbolicLink();
  } catch {
    return false;
  }
}

function resolveStateRoot() {
  const configured = process.env.TRADING_MAX_STATE_ROOT?.trim();
  return configured ? path.resolve(configured) : null;
}

function matchesOwnRecord(filePath, pid, startedAt) {
  try {
    if (isSymlinkPath(filePath)) return false;
    const existing = JSON.parse(readFileSync(filePath, "utf8"));
    return existing?.pid === pid && existing?.started_at === (startedAt ?? null);
  } catch {
    return false;
  }
}

function writeWebRuntimeFile(filePath, payload) {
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
      if (error?.code !== "ENOENT" && !cleanupWarningIssued) {
        cleanupWarningIssued = true;
        console.warn("Web runtime cleanup failed. Check runtime/.pending-web-*.tmp");
      }
    }
    throw publishError;
  }
}

export function installWebRuntime() {
  const dataRoot = resolveStateRoot();
  const backend = process.env.PORTFOLIO_BACKEND_URL?.replace(/\/+$/, "") ?? null;
  process.env.TRADING_MAX_WEB_CACHE_SCOPE = createHash("sha256")
    .update(JSON.stringify([process.env.TRADING_MAX_ENV, process.env.TRADING_MAX_STATE_ROOT, backend]))
    .digest("hex");
  delete process.env.TRADING_MAX_STATE_ROOT;
  delete process.env.TRADING_MAX_API_TOKEN;
  if (process.env.TRADING_MAX_WEB_SESSIONS === "1") delete process.env.PORTFOLIO_BACKEND_TOKEN;
  if (dataRoot) process.once("trading-max:web-start", (status, enforced) => publishRuntime(dataRoot, status, enforced));
}

function publishRuntime(dataRoot, status, enforced) {
  const filePath = path.join(dataRoot, "runtime", WEB_RUNTIME_FILENAME);
  const host = os.hostname();
  const pid = process.pid;
  let stopped = false;

  const publish = (state) => {
    try {
      if (state === "stopped" && !matchesOwnRecord(filePath, pid, status.startedAt)) {
        return;
      }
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
        host_guard: enforced ? "ok" : "degraded",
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
