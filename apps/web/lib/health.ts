import type { HealthDetails, RefreshJob } from "@/lib/types";

export type HealthLocale = "zh" | "en";

const ZH_SECOND = "\u79d2";
const ZH_MINUTE = "\u5206\u949f";
const ZH_MINUTE_SHORT = "\u5206";

function byNewest(left: RefreshJob, right: RefreshJob) {
  return Date.parse(right.createdAt) - Date.parse(left.createdAt) ||
    right.createdAt.localeCompare(left.createdAt);
}

function byJobTimestamp(left: string, right: string) {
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

export function shortRunId(value: string | null | undefined): string {
  if (!value) return "—";
  return value.length > 16 ? `${value.slice(0, 8)}…${value.slice(-6)}` : value;
}

export function unresolvedScopeFailures(
  details: HealthDetails | null | undefined,
): RefreshJob[] {
  if (!details) return [];
  if (Array.isArray(details.latestTerminalJobs)) {
    return details.latestTerminalJobs
      .filter((job) => job.status === "failed" || job.status === "interrupted")
      .sort(byNewest);
  }
  const { refresh } = details;
  const jobs = Array.isArray(details.jobs) ? details.jobs : [];
  const terminalJobs = [
    refresh?.latestJob,
    refresh?.latestFullJob,
    refresh?.latestIntradayJob,
    refresh?.nightly?.lastJob,
    refresh?.live?.lastJob,
    refresh?.intraday?.lastJob,
    refresh?.performance?.lastJob,
    refresh?.research?.lastJob,
    ...jobs,
  ].filter((job): job is RefreshJob =>
    job?.status === "succeeded" || job?.status === "failed" || job?.status === "interrupted",
  ).sort(byLatestOutcome);
  const latest = new Map<RefreshJob["scope"], RefreshJob>();
  for (const job of terminalJobs) {
    if (!latest.has(job.scope)) latest.set(job.scope, job);
  }
  return [...latest.values()].filter((job) => job.status !== "succeeded").sort(byNewest);
}
