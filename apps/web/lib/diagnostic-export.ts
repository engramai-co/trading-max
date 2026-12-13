import type { DeploymentVersionSummary } from "./health";
import type { HealthDetails } from "./types";

function choice(value: unknown, allowed: readonly string[]) {
  return typeof value === "string" && allowed.includes(value) ? value : null;
}

function count(value: unknown) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= 1_000_000
    ? value
    : null;
}

export function diagnosticSummary(details: HealthDetails, versions: DeploymentVersionSummary) {
  const queue = details.health?.queue ?? details.readiness?.queue;
  return {
    format: 1,
    exportedAt: new Date().toISOString(),
    service: choice(details.health?.status, ["ok", "degraded"]),
    readiness: choice(details.readiness?.status, ["ready", "not_ready", "degraded"]),
    components: versions.components.slice(0, 12).map(({ kind, version, healthy }) => ({
      kind: choice(kind, ["web", "api", "worker"]),
      version: typeof version === "string" && /^\d{1,3}\.\d{1,3}\.\d{1,4}$/.test(version) ? version : null,
      healthy: typeof healthy === "boolean" ? healthy : null,
    })),
    queue: queue ? {
      queued: count(queue.queued),
      running: count(queue.running),
      succeeded: count(queue.succeeded),
      failed: count(queue.failed),
      interrupted: count(queue.interrupted),
    } : null,
    checks: details.errors.slice(0, 12).map(({ scope, status }) => ({
      scope: choice(scope, ["health", "readiness", "refresh", "jobs", "backend"]),
      status: typeof status === "number" && status >= 100 && status <= 599 ? count(status) : null,
    })),
  };
}

export function downloadDiagnostics(details: HealthDetails, versions: DeploymentVersionSummary) {
  const summary = diagnosticSummary(details, versions);
  const file = new Blob([JSON.stringify(summary, null, 2)], { type: "application/json" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(file);
  link.download = "trading-max-diagnostics.json";
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
