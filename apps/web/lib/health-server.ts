import "server-only";

import { backendFetch, backendUrl } from "@/lib/backend";
import {
  webBuildCommit,
  webBuildId,
  webBuildTime,
  webBuildVersion,
} from "@/lib/web-build";
import type {
  HealthDetails,
  HealthProbeError,
  HealthResponse,
  JobListResponse,
  RefreshState,
  RuntimeComponentStatus,
} from "@/lib/types";

const SERVER_STARTED_AT = new Date(
  Date.now() - Math.max(0, typeof process.uptime === "function" ? process.uptime() : 0) * 1000,
).toISOString();

function cleanBuildField(value: string | undefined): string | null {
  const trimmed = value?.trim();
  return trimmed ? trimmed : null;
}

export function webComponentRuntimeStatus(): RuntimeComponentStatus | null {
  const embeddedBuildId = cleanBuildField(webBuildId);
  const embeddedVersion = cleanBuildField(webBuildVersion);
  const embeddedCommit = cleanBuildField(webBuildCommit);
  const embeddedBuildTime = cleanBuildField(webBuildTime);
  const hasEmbeddedBuild =
    process.env.NODE_ENV === "production" ||
    Boolean(embeddedBuildId || embeddedCommit || embeddedBuildTime);

  const version = hasEmbeddedBuild
    ? embeddedVersion
    : embeddedVersion ??
      cleanBuildField(process.env.NEXT_PUBLIC_TRADING_MAX_WEB_VERSION) ??
      cleanBuildField(process.env.TRADING_MAX_BUILD_VERSION);
  const gitCommit = hasEmbeddedBuild
    ? embeddedCommit
    : embeddedCommit ??
      cleanBuildField(process.env.NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT) ??
      cleanBuildField(process.env.TRADING_MAX_BUILD_COMMIT);
  const buildTime = hasEmbeddedBuild
    ? embeddedBuildTime
    : embeddedBuildTime ??
      cleanBuildField(process.env.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME) ??
      cleanBuildField(process.env.TRADING_MAX_BUILD_TIME);
  const buildId = hasEmbeddedBuild
    ? embeddedBuildId
    : embeddedBuildId ?? cleanBuildField(process.env.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID);

  if (!version && !gitCommit && !buildTime && !buildId) {
    return null;
  }
  return {
    version,
    gitCommit,
    buildTime,
    startedAt: SERVER_STARTED_AT,
    buildId,
  };
}

type Probe<T> =
  | { ok: true; data: T }
  | { ok: false; error: HealthProbeError };

function errorDetail(scope: HealthProbeError["scope"], status: number | null) {
  const label = scope === "backend" ? "backend" : `${scope} probe`;
  return status === null ? `${label} unavailable` : `${label} returned HTTP ${status}`;
}

async function probe<T>(
  scope: Exclude<HealthProbeError["scope"], "backend">,
  pathname: string,
  signal?: AbortSignal,
): Promise<Probe<T>> {
  try {
    const response = await backendFetch(pathname, { signal });
    const text = await response.text();
    if (!response.ok) {
      let detail = errorDetail(scope, response.status);
      try {
        const payload = JSON.parse(text) as { detail?: unknown };
        if (typeof payload.detail === "string" && payload.detail.length <= 240) {
          detail = payload.detail;
        }
      } catch {}
      return { ok: false, error: { scope, status: response.status, detail } };
    }
    if (!text) {
      return {
        ok: false,
        error: { scope, status: response.status, detail: `${scope} returned an empty response` },
      };
    }
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return {
        ok: false,
        error: { scope, status: response.status, detail: `${scope} returned an invalid response` },
      };
    }
    return { ok: true, data: parsed as T };
  } catch {
    return {
      ok: false,
      error: { scope, status: null, detail: errorDetail(scope, null) },
    };
  }
}

function unavailableDetails(checkedAt: string): HealthDetails {
  return {
    checkedAt,
    health: null,
    refresh: null,
    jobs: [],
    errors: [{ scope: "backend", status: null, detail: "Portfolio backend is not configured" }],
  };
}

function pickHealthSummary(raw: HealthResponse): HealthResponse {
  return {
    status: raw.status,
    service: raw.service,
    latestRunId: raw.latestRunId ?? null,
    activeJobId: raw.activeJobId ?? null,
    ...(raw.queue
      ? {
          queue: {
            queued: raw.queue.queued ?? 0,
            running: raw.queue.running ?? 0,
          },
        }
      : {}),
  };
}

export async function loadHealthDetails({
  signal,
}: { signal?: AbortSignal } = {}): Promise<HealthDetails> {
  const checkedAt = new Date().toISOString();
  if (!backendUrl()) return unavailableDetails(checkedAt);

  const [health, refresh, jobs] = await Promise.all([
    probe<HealthResponse>("health", "/health", signal),
    probe<RefreshState>("refresh", "/v1/refresh-state", signal),
    probe<JobListResponse>("jobs", "/v1/jobs?limit=12", signal),
  ]);
  const jobsResult: Probe<JobListResponse> =
    jobs.ok && !Array.isArray(jobs.data.jobs)
      ? { ok: false, error: { scope: "jobs", status: 200, detail: "jobs returned an invalid response" } }
      : jobs;
  const errors = [health, refresh, jobsResult]
    .filter((result): result is { ok: false; error: HealthProbeError } => !result.ok)
    .map((result) => result.error);
  const jobPayload = jobsResult.ok ? jobsResult.data : undefined;
  return {
    checkedAt,
    health: health.ok ? pickHealthSummary(health.data) : null,
    refresh: refresh.ok ? refresh.data : null,
    jobs: jobPayload?.jobs ?? [],
    latestTerminalJobs: Array.isArray(jobPayload?.latestTerminalJobs) ? jobPayload.latestTerminalJobs : undefined,
    errors,
  };
}
