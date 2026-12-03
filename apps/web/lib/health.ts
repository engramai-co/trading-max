import type {
  BackupFreshness,
  HealthDetails,
  HealthWorker,
  RefreshJob,
  RefreshState,
  RuntimeComponentStatus,
  SqliteRuntimeStatus,
} from "@/lib/types";

export const DEPLOY_VERSION_GRACE_SECONDS = 30;
const DEPLOY_CLOCK_SKEW_TOLERANCE_MS = 5_000;

export type DeploymentVersionStatus = "matched" | "settling" | "mismatch" | "unknown";

export type DeploymentComponentRecord = {
  kind: "web" | "api" | "worker";
  id: string;
  pid?: number | null;
  live: boolean;
  version: string | null;
  gitCommit: string | null;
  buildTime: string | null;
  startedAt: string | null;
  status: string | null;
  healthy: boolean | null;
  leaseSeconds: number | null;
  sqlite: SqliteRuntimeStatus | null;
};

export type DeploymentVersionSummary = {
  status: DeploymentVersionStatus;
  mismatch: boolean;
  settling: boolean;
  components: DeploymentComponentRecord[];
  identifiableCount: number;
  missingMetadataIds: string[];
  graceRemainingSeconds: number | null;
};

function cleanMeta(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

function normalizeVersionValue(value: string): string {
  return value.trim().replace(/^v(?=\d)/i, "");
}

function normalizeCommitValue(value: string): string {
  return value.trim().toLowerCase();
}

function workersList(details: HealthDetails | null | undefined): HealthWorker[] {
  const workers = details?.health?.workers;
  if (Array.isArray(workers) && workers.length > 0) return workers;
  const fallback = details?.health?.worker ?? details?.readiness?.worker;
  return fallback ? [fallback] : [];
}

function isWorkerLive(worker: HealthWorker): boolean {
  if (worker.status === "stopped" || worker.status === "stopping") return false;
  const mainLane = worker.lanes?.find((lane) => lane.lane === "main");
  if (mainLane) {
    if (mainLane.status === "stopped" || mainLane.status === "stopping") return false;
    if (!mainLane.healthy) return false;
    // Guard synthetic fixtures where worker.healthy was set false without updating lanes.
    if (worker.healthy === false && worker.live_healthy !== false) return false;
    return true;
  }
  if (worker.lanes && worker.lanes.length > 0) {
    return false;
  }
  if (worker.healthy) return true;
  return (
    worker.live_healthy === false &&
    (worker.status === "starting" || worker.status === "idle" || worker.status === "running") &&
    worker.age_seconds != null &&
    worker.age_seconds <= 120
  );
}

function componentsDiffer(
  left: DeploymentComponentRecord,
  right: DeploymentComponentRecord,
): boolean {
  if (
    left.version !== null &&
    right.version !== null &&
    normalizeVersionValue(left.version) !== normalizeVersionValue(right.version)
  ) {
    return true;
  }
  if (
    left.gitCommit !== null &&
    right.gitCommit !== null &&
    normalizeCommitValue(left.gitCommit) !== normalizeCommitValue(right.gitCommit)
  ) {
    return true;
  }
  return false;
}

function componentFromRuntime(
  kind: "web" | "api",
  id: string,
  runtime: RuntimeComponentStatus | null | undefined,
  sqlite: SqliteRuntimeStatus | null = null,
  includeEmpty = false,
): DeploymentComponentRecord | null {
  if (!runtime && !sqlite && !includeEmpty) return null;
  return {
    kind,
    id,
    live: true,
    version: cleanMeta(runtime?.version),
    gitCommit: cleanMeta(runtime?.gitCommit),
    buildTime: cleanMeta(runtime?.buildTime),
    startedAt: cleanMeta(runtime?.startedAt),
    status: "active",
    healthy: true,
    leaseSeconds: null,
    sqlite,
  };
}

export function evaluateDeploymentVersions(
  details: HealthDetails | null | undefined,
): DeploymentVersionSummary {
  const health = details?.health;
  const readiness = details?.readiness;
  const webRuntime = details?.web ?? health?.web ?? null;
  const apiRuntime = health?.api ?? null;
  const apiSqlite = health?.sqlite ?? readiness?.sqlite ?? null;
  const apiAnswered = Boolean(health || readiness);
  const components: DeploymentComponentRecord[] = [];

  const webRecord = componentFromRuntime("web", "web", webRuntime);
  if (webRecord) components.push(webRecord);

  const apiRecord = componentFromRuntime("api", "api", apiRuntime, apiSqlite, apiAnswered);
  if (apiRecord) components.push(apiRecord);

  for (const worker of workersList(details)) {
    components.push({
      kind: "worker",
      id: worker.worker_id || "worker",
      pid: worker.pid ?? null,
      live: isWorkerLive(worker),
      version: cleanMeta(worker.version),
      gitCommit: cleanMeta(worker.git_commit),
      buildTime: cleanMeta(worker.build_time),
      startedAt: cleanMeta(worker.started_at),
      status: worker.status ?? null,
      healthy: worker.healthy,
      leaseSeconds: worker.lease_seconds ?? null,
      sqlite: worker.sqlite ?? null,
    });
  }

  const activeComponents = components.filter((item) => item.live);
  const identifiable = activeComponents.filter(
    (item) => item.version !== null || item.gitCommit !== null,
  );
  const missingMetadataIds = activeComponents
    .filter((item) => item.version === null && item.gitCommit === null)
    .map((item) => item.id);

  // 1. Confirmed conflicts across live components always take precedence, with
  // the 30-second grace bound specifically to the pairs that differ.
  const differingPairs: Array<[DeploymentComponentRecord, DeploymentComponentRecord]> = [];
  for (let i = 0; i < identifiable.length; i += 1) {
    for (let j = i + 1; j < identifiable.length; j += 1) {
      if (componentsDiffer(identifiable[i], identifiable[j])) {
        differingPairs.push([identifiable[i], identifiable[j]]);
      }
    }
  }

  if (differingPairs.length > 0) {
    const checkedMs = Date.parse(details?.checkedAt ?? "");
    const referenceNowMs = Number.isFinite(checkedMs) ? checkedMs : Date.now();
    const remainingSeconds: number[] = [];

    for (const [left, right] of differingPairs) {
      const pairStartedMs = [
        Date.parse(left.startedAt ?? ""),
        Date.parse(right.startedAt ?? ""),
      ].filter(Number.isFinite);
      if (pairStartedMs.length === 0) {
        return {
          status: "mismatch",
          mismatch: true,
          settling: false,
          components,
          identifiableCount: identifiable.length,
          missingMetadataIds,
          graceRemainingSeconds: 0,
        };
      }
      const newestStartedMs = Math.max(...pairStartedMs);
      const elapsedMs = referenceNowMs - newestStartedMs;
      const withinGrace =
        elapsedMs >= -DEPLOY_CLOCK_SKEW_TOLERANCE_MS &&
        elapsedMs <= DEPLOY_VERSION_GRACE_SECONDS * 1000;
      if (!withinGrace) {
        return {
          status: "mismatch",
          mismatch: true,
          settling: false,
          components,
          identifiableCount: identifiable.length,
          missingMetadataIds,
          graceRemainingSeconds: 0,
        };
      }
      const clampedElapsedSeconds = Math.max(0, elapsedMs / 1000);
      remainingSeconds.push(
        Math.max(1, Math.ceil(DEPLOY_VERSION_GRACE_SECONDS - clampedElapsedSeconds)),
      );
    }

    return {
      status: "settling",
      mismatch: false,
      settling: true,
      components,
      identifiableCount: identifiable.length,
      missingMetadataIds,
      graceRemainingSeconds: Math.min(...remainingSeconds),
    };
  }

  // 2. Without confirmed conflicts, only report matched when web and api are
  // present, >= 2 active components exist, and every active component reports
  // comparable version+commit.
  const allComparable =
    webRecord !== null &&
    apiRecord !== null &&
    activeComponents.length >= 2 &&
    missingMetadataIds.length === 0 &&
    activeComponents.every((item) => item.version !== null && item.gitCommit !== null);

  if (!allComparable) {
    return {
      status: "unknown",
      mismatch: false,
      settling: false,
      components,
      identifiableCount: identifiable.length,
      missingMetadataIds,
      graceRemainingSeconds: null,
    };
  }

  return {
    status: "matched",
    mismatch: false,
    settling: false,
    components,
    identifiableCount: identifiable.length,
    missingMetadataIds,
    graceRemainingSeconds: null,
  };
}

export type HealthTone =
  | "setup"
  | "ready"
  | "running"
  | "degraded"
  | "unavailable"
  | "unknown";

export type HealthLocale = "zh" | "en";

export function flowVerificationText(
  schedule: RefreshState["live"] | null,
  locale: HealthLocale = "en",
): string {
  if (schedule?.flowVerificationStatus === "no_snapshot") {
    return locale === "zh" ? "尚无快照" : "No snapshot yet";
  }
  const count = schedule?.flowUnverifiedCount;
  const total = schedule?.flowAnchorCount;
  if (
    schedule?.flowVerificationStatus !== "available" ||
    count == null || total == null ||
    !Number.isInteger(count) || !Number.isInteger(total) ||
    count < 0 || total < count
  ) {
    return locale === "zh" ? "验证状态不可用" : "Verification unavailable";
  }
  if (total === 0) return locale === "zh" ? "暂无保留估值点" : "No retained valuations";
  const format = new Intl.NumberFormat(locale === "zh" ? "zh-CN" : "en-GB");
  return locale === "zh"
    ? `${format.format(count)} / ${format.format(total)} 个估值点待验证`
    : `${format.format(count)} of ${format.format(total)} ${total === 1 ? "valuation" : "valuations"} unverified`;
}

const ZH_SECOND = "\u79d2";
const ZH_MINUTE = "\u5206\u949f";
const ZH_MINUTE_SHORT = "\u5206";
const ZH_HOUR = "\u5c0f\u65f6";
const ZH_DAY = "\u5929";

function isFullAccountJob(job: RefreshJob | null | undefined): job is RefreshJob {
  return Boolean(
    job &&
      (job.scope === "all" || job.scope === "accounts") &&
      (job.trigger === "on_demand" || job.trigger === "nightly"),
  );
}

function byNewest(left: RefreshJob, right: RefreshJob) {
  return Date.parse(right.createdAt) - Date.parse(left.createdAt) ||
    right.createdAt.localeCompare(left.createdAt);
}

function byJobTimestamp(left: string, right: string) {
  // Date.parse truncates the queue's microsecond timestamps to milliseconds.
  const fraction = (value: string) => Number(value.match(/\.\d+/)?.[0] ?? 0);
  return Date.parse(right) - Date.parse(left) || fraction(right) - fraction(left);
}

function byLatestOutcome(left: RefreshJob, right: RefreshJob) {
  const leftAt = left.finishedAt ?? left.startedAt ?? left.createdAt;
  const rightAt = right.finishedAt ?? right.startedAt ?? right.createdAt;
  const byTime = byJobTimestamp(leftAt, rightAt) || byJobTimestamp(left.createdAt, right.createdAt);
  if (byTime || left.jobId === right.jobId) return byTime;
  return left.jobId < right.jobId ? 1 : -1;
}

export function latestFullAccountJob(
  details: HealthDetails | null,
): RefreshJob | null {
  if (!details) return null;
  if (isFullAccountJob(details.refresh?.latestFullJob)) {
    return details.refresh.latestFullJob;
  }
  return (
    details.jobs.filter(isFullAccountJob).sort(byNewest)[0] ?? null
  );
}

function activeAccountJob(
  details: HealthDetails | null,
): RefreshJob | null {
  if (!details) return null;
  const activeJobId =
    details.refresh?.activeJobId ?? details.health?.activeJobId ?? null;
  if (!activeJobId) return null;
  const candidate = [
    details.refresh?.latestJob,
    details.refresh?.latestFullJob,
    ...details.jobs,
  ].find((job) => job?.jobId === activeJobId);
  return isFullAccountJob(candidate) &&
    (candidate.status === "queued" || candidate.status === "running")
    ? candidate
    : null;
}

export function latestStage(job: RefreshJob | null): RefreshJob["stages"][number] | null {
  if (!job || job.stages.length === 0) return null;
  return (
    job.stages.find((stage) => stage.status === "running") ??
    job.stages.find((stage) => stage.status === "failed") ??
    job.stages.find((stage) => stage.status === "interrupted") ??
    job.stages.findLast((stage) => stage.status !== "queued") ??
    job.stages[0]
  );
}

export function formatInterval(
  seconds: number | null | undefined,
  locale: HealthLocale = "en",
): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return "—";
  }
  const value = Math.max(0, Math.round(seconds));
  if (value < 60) return locale === "zh" ? `${value} ${ZH_SECOND}` : `${value}s`;
  const minutes = Math.round(value / 60);
  if (minutes < 60) return locale === "zh" ? `${minutes} ${ZH_MINUTE}` : `${minutes} min`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return locale === "zh" ? `${hours} ${ZH_HOUR}` : `${hours}h`;
  const days = Math.round(hours / 24);
  return locale === "zh" ? `${days} ${ZH_DAY}` : `${days}d`;
}

export function formatDuration(
  seconds: number | null | undefined,
  locale: HealthLocale = "en",
): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return "—";
  }
  const value = Math.max(0, Math.round(seconds));
  if (value < 60) return locale === "zh" ? `${value} ${ZH_SECOND}` : `${value}s`;
  const minutes = Math.floor(value / 60);
  const remainder = value % 60;
  if (locale === "zh") {
    return remainder
      ? `${minutes} ${ZH_MINUTE_SHORT} ${remainder} ${ZH_SECOND}`
      : `${minutes} ${ZH_MINUTE}`;
  }
  return remainder ? `${minutes}m ${remainder}s` : `${minutes}m`;
}

export function durationBetween(
  startedAt: string | null,
  finishedAt: string | null,
  locale: HealthLocale = "en",
): string {
  if (!startedAt) return "—";
  const end = finishedAt ? Date.parse(finishedAt) : Date.now();
  const start = Date.parse(startedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) {
    return "—";
  }
  return formatDuration((end - start) / 1000, locale);
}

export function formatAge(
  seconds: number | null | undefined,
  locale: HealthLocale = "en",
): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return "—";
  }
  return formatInterval(seconds, locale);
}

const STANDARD_BUDGET_ERRORS = new Set([
  "backup time budget exceeded",
  "backup time budget exceeded; inspect progress before retrying",
]);

export function backupFailureMessage(
  failure: BackupFreshness,
  locale: HealthLocale,
): string {
  const hasAge =
    failure.ageSeconds !== null &&
    failure.ageSeconds !== undefined &&
    Number.isFinite(failure.ageSeconds);
  const age = formatAge(failure.ageSeconds, locale);
  const summary = failure.status === "stalled"
    ? hasAge
      ? locale === "zh"
        ? `备份连续超时未完成。最近的恢复点距今 ${age}。`
        : `Backup stalled on its time budget. The latest recovery point is ${age} old.`
      : locale === "zh"
        ? "备份连续超时未完成。尚未发布恢复点。"
        : "Backup stalled on its time budget. No recovery point has been published."
    : locale === "zh"
      ? `备份已过期。最近的恢复点距今 ${age}。`
      : `Backup is overdue. The latest recovery point is ${age} old.`;
  const detail = failure.lastError?.trim();
  if (!detail || (failure.status === "stalled" && STANDARD_BUDGET_ERRORS.has(detail))) {
    return summary;
  }
  return `${summary} ${locale === "zh" ? "最近一次错误：" : "Last error: "}${detail}`;
}

export function shortRunId(value: string | null | undefined): string {
  if (!value) return "—";
  return value.length > 16 ? `${value.slice(0, 8)}…${value.slice(-6)}` : value;
}

/** A newer queued or running retry leaves the last completed outcome in place. */
export function unresolvedScopeFailures(
  details: HealthDetails | null | undefined,
): RefreshJob[] {
  if (!details) return [];
  if (details.latestTerminalJobs) {
    return details.latestTerminalJobs.filter((job) => job.status === "failed" || job.status === "interrupted").sort(byNewest);
  }
  // Older services only provide the recent list and scheduler pointers.
  const { refresh } = details;
  const terminalJobs = [
    refresh?.latestJob,
    refresh?.latestFullJob,
    refresh?.latestIntradayJob,
    refresh?.nightly?.lastJob,
    refresh?.live?.lastJob,
    refresh?.intraday?.lastJob,
    refresh?.performance?.lastJob,
    refresh?.research?.lastJob,
    ...details.jobs,
  ].filter((job): job is RefreshJob =>
    job?.status === "succeeded" || job?.status === "failed" || job?.status === "interrupted",
  ).sort(byLatestOutcome);
  const latest = new Map<RefreshJob["scope"], RefreshJob>();
  for (const job of terminalJobs) {
    if (!latest.has(job.scope)) latest.set(job.scope, job);
  }
  return [...latest.values()].filter((job) => job.status !== "succeeded").sort(byNewest);
}

export function deriveHealthDecision(
  details: HealthDetails | null | undefined,
  { localWorkspace = false, readOnly = false } = {},
) {
  const health = details?.health;
  const readiness = details?.readiness;
  const backup = readiness?.backupFreshness;
  const backupFailure = !readOnly && (backup?.status === "stale" || backup?.status === "stalled")
    ? backup : null;
  const queue = health?.queue ?? readiness?.queue;
  const worker = health?.worker ?? readiness?.worker;
  const queued = queue?.queued ?? 0;
  const running = queue?.running ?? 0;
  const failures = unresolvedScopeFailures(details);
  const eventFailures = health?.eventRefreshes?.filter((event) => event.failedSources > 0)
    .sort((left, right) => left.kind.localeCompare(right.kind)) ?? [];
  const errors = details?.errors ?? [];
  const backendUnavailable = errors.some((error) => error.scope === "backend");
  const latestRunId = health?.latestRunId ?? readiness?.latestRunId ?? null;
  const noSnapshotError = "FileNotFoundError: no typed snapshot has been published";
  const expectedEmpty = (error?: string | null) => !error || error === noSnapshotError;
  const bootstrapError = [health?.bootstrapError, readiness?.bootstrapError].find((error) => !expectedEmpty(error))
    ?? health?.bootstrapError ?? readiness?.bootstrapError;
  const emptySnapshot = health?.status === "degraded" && readiness?.status === "not_ready" &&
    health.latestRunId === null && readiness.latestRunId === null &&
    expectedEmpty(health.bootstrapError) && expectedEmpty(readiness.bootstrapError);
  const activeFullJob = activeAccountJob(details ?? null);
  const firstSync = emptySnapshot && Boolean(activeFullJob);
  const setup = emptySnapshot && localWorkspace && details?.jobs.length === 0 &&
    !details.refresh?.latestJob && !details.latestTerminalJobs?.length && !latestFullAccountJob(details) &&
    queue?.succeeded === 0 && queue.failed === 0 && queue.interrupted === 0 &&
    queued === 0 && running === 0;
  const apiReachable = health?.status === "ok" || setup || firstSync;
  const readinessIssue = Boolean(readiness && readiness.status !== "ready" && !setup && !firstSync);
  const bootstrapIssue = bootstrapError && !(
    bootstrapError === noSnapshotError && !latestRunId && (localWorkspace || firstSync)
  ) ? bootstrapError : null;
  const serviceHealthy = apiReachable && worker?.healthy === true && !bootstrapIssue &&
    (setup || firstSync || (readiness?.status === "ready" && latestRunId !== null));
  const versions = evaluateDeploymentVersions(details);
  const versionMismatch = versions.mismatch;
  const tone: HealthTone = !details ? "unknown"
    : backendUnavailable && !health && !readiness && !details.refresh ? "unavailable"
    : !serviceHealthy || errors.length || failures.length || eventFailures.length || backupFailure || versionMismatch ? "degraded"
    : setup ? "setup"
    : activeFullJob || queued > 0 || running > 0 ? "running"
    : "ready";
  const snapshot = latestRunId ? "published" : tone === "setup" ? "setup" : "unpublished";
  const age = health?.artifactAgeSeconds;
  const stale = !readOnly && snapshot === "published" && age != null && age > 86_400;
  const checkedTime = Date.parse(details?.checkedAt ?? "");
  const snapshotTime = snapshot === "published" && age != null && Number.isFinite(age) &&
    Number.isFinite(checkedTime)
    ? new Date(checkedTime - age * 1000).toISOString() : null;
  const scheduleUnavailable = !details?.refresh || backendUnavailable || errors.some((error) => error.scope === "refresh");
  const jobsUnavailable = backendUnavailable || errors.some((error) => error.scope === "jobs");
  const serviceErrors = errors.filter((error) => error.scope !== "refresh" && error.scope !== "jobs");
  const serviceIssue = !serviceHealthy || serviceErrors.length > 0;
  const semanticKey = details && JSON.stringify([
    tone, snapshot, stale, apiReachable, readinessIssue, worker?.healthy, Boolean(bootstrapIssue),
    versionMismatch,
    failures.map((job) => job.scope + ":" + job.status).sort(),
    eventFailures.map((event) => [
      event.kind, event.failedSources, event.failures?.map((failure) => failure.source).sort(),
    ]),
    backupFailure && [backupFailure.status, backupFailure.lastError],
    [...new Set(errors.map((error) => error.scope))].sort(), scheduleUnavailable, jobsUnavailable,
  ]);
  return {
    latestRunId, failures, tone, snapshot, stale, snapshotTime, queued, running, worker,
    apiReachable, readinessIssue, bootstrapIssue, serviceHealthy, serviceIssue, serviceErrors, eventFailures, backupFailure,
    versions, versionMismatch,
    scheduleUnavailable, jobsUnavailable, lastSuccess: queue?.last_success_at, semanticKey,
  };
}
