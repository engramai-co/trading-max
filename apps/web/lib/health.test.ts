import { describe, expect, it } from "vitest";

import {
  durationBetween,
  formatDuration,
  shortRunId,
  unresolvedScopeFailures,
} from "@/lib/health";
import type { HealthDetails, RefreshJob } from "@/lib/types";

function job(overrides: Partial<RefreshJob> = {}): RefreshJob {
  return {
    jobId: "job-1",
    scope: "accounts",
    skipSync: false,
    trigger: "on_demand",
    scheduledFor: null,
    status: "succeeded",
    createdAt: "2026-08-11T07:58:00.000Z",
    startedAt: "2026-08-11T07:58:01.000Z",
    finishedAt: "2026-08-11T07:58:30.000Z",
    snapshotRunId: "run-1",
    returnCode: 0,
    error: null,
    tickers: [],
    stages: [
      {
        name: "snapshot",
        label: "Publish snapshot",
        status: "succeeded",
        startedAt: "2026-08-11T07:58:02.000Z",
        finishedAt: "2026-08-11T07:58:29.000Z",
        returnCode: 0,
        error: null,
      },
    ],
    ...overrides,
  };
}

function details(overrides: Partial<HealthDetails> = {}): HealthDetails {
  return {
    checkedAt: "2026-08-11T08:00:05.000Z",
    health: {
      status: "ok",
      service: "trading_max-api",
      latestRunId: "run-1",
      activeJobId: null,
      queue: { queued: 0, running: 0 },
    },
    refresh: null,
    jobs: [job()],
    errors: [],
    ...overrides,
  };
}

describe("update formatting", () => {
  it("formats durations and run identifiers in both locales", () => {
    expect(formatDuration(65)).toBe("1m 5s");
    expect(formatDuration(65, "zh")).toBe("1 分 5 秒");
    expect(durationBetween("2026-08-11T08:00:00.000Z", "2026-08-11T08:01:05.000Z")).toBe("1m 5s");
    expect(shortRunId(null)).toBe("—");
    expect(shortRunId("short-id")).toBe("short-id");
    expect(shortRunId("20261118-080000-abcdef123456")).toBe("20261118…123456");
  });
});

describe("unresolved scope failures", () => {
  it("does not infer a failure from partial history when terminal jobs are unavailable", () => {
    expect(unresolvedScopeFailures(details({ jobs: [job({ status: "failed" })] }))).toEqual([]);
  });

  it("tracks unresolved failures per scope across recent successes and clears on recovery", () => {
    const perfFailed = job({
      jobId: "perf-failed",
      scope: "performance",
      trigger: "performance",
      status: "failed",
      createdAt: "2026-08-11T07:50:00Z",
      error: "Performance build failed",
    });
    const liveSucceeded = job({
      jobId: "live-ok",
      scope: "live",
      trigger: "live",
      status: "succeeded",
      createdAt: "2026-08-11T07:55:00.500Z",
    });
    const perfSucceeded = job({
      jobId: "perf-ok",
      scope: "performance",
      trigger: "performance",
      status: "succeeded",
      createdAt: "2026-08-11T08:00:00.000Z",
    });
    const degraded = details({
      latestTerminalJobs: [perfFailed, liveSucceeded],
      jobs: [liveSucceeded],
    });
    expect(unresolvedScopeFailures(degraded).map((item) => item.jobId)).toEqual(["perf-failed"]);

    for (const status of ["queued", "running"] as const) {
      const retry = { ...perfSucceeded, jobId: "perf-retry", status };
      const retrying = unresolvedScopeFailures({
        ...degraded,
        jobs: [retry, liveSucceeded, perfFailed],
      });
      expect(retrying.map((item) => item.jobId)).toEqual(["perf-failed"]);
    }

    const recovered = details({
      latestTerminalJobs: [perfSucceeded, liveSucceeded],
      jobs: [perfSucceeded, liveSucceeded, perfFailed],
    });
    expect(unresolvedScopeFailures(recovered)).toEqual([]);
  });

  it("handles missing or partial details payloads without throwing", () => {
    expect(unresolvedScopeFailures(null)).toEqual([]);
    expect(unresolvedScopeFailures({} as HealthDetails)).toEqual([]);
  });
});
