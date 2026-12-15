import { describe, expect, it } from "vitest";

import {
  durationBetween,
  formatDuration,
  shortRunId,
  unresolvedScopeFailures,
} from "@/lib/health";
import type {
  HealthDetails,
  RefreshJob,
  RefreshState,
} from "@/lib/types";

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

function refresh(overrides: Partial<RefreshState> = {}): RefreshState {
  return {
    activeJobId: null,
    latestJob: job(),
    latestFullJob: job(),
    latestIntradayJob: null,
    nightly: {
      enabled: true,
      timezone: "Europe/London",
      localTime: "06:30 · 12:00 · 17:30 · 22:30",
      localTimes: ["06:30", "12:00", "17:30", "22:30"],
      nextRunAt: "2026-08-12T05:30:00.000Z",
      lastJob: null,
    },
    intraday: {
      enabled: true,
      timezone: "Europe/London",
      intervalSeconds: 600,
      windowStart: "00:00",
      windowEnd: "00:00",
      weekdays: [1, 2, 3, 4, 5, 6, 7],
      nextRunAt: "2026-08-11T08:10:00.000Z",
      lastJob: null,
      consecutiveFailures: 0,
      submittedCount: 10,
      succeededCount: 10,
      failedCount: 0,
      flowUnverifiedCount: 0,
      flowAnchorCount: 25,
      flowSnapshotRunId: "run-1",
      flowVerificationStatus: "available",
      skippedBusyCount: 0,
      lastError: null,
    },
    alerts: {
      enabled: true,
      phase: "running",
      heldIntervalSeconds: 300,
      watchlistIntervalSeconds: 900,
      lastAttemptAt: null,
      lastSuccessAt: null,
      heldUpdatedAt: null,
      watchlistUpdatedAt: null,
      quoteCount: 0,
      activeAlertCount: 0,
      lastError: null,
    },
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
    refresh: refresh(),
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
  it("keeps a later-finishing failure visible when older services return overlapping jobs", () => {
    const slowFailure = job({
      jobId: "slow-failure",
      scope: "cfd",
      status: "failed",
      createdAt: "2026-11-01T00:00:00+00:00",
      startedAt: null,
      finishedAt: "2026-11-03T00:00:00+00:00",
    });
    const quickSuccess = job({
      jobId: "quick-success",
      scope: "cfd",
      status: "succeeded",
      createdAt: "2026-11-02T00:00:00+00:00",
      startedAt: null,
      finishedAt: "2026-11-02T00:00:00+00:00",
    });
    const olderService = details({ jobs: [quickSuccess, slowFailure] });

    expect(unresolvedScopeFailures(olderService)).toEqual([slowFailure]);
  });

  it("uses start time, creation time and job ID to resolve legacy terminal outcomes", () => {
    const failure = job({
      jobId: "z-failure",
      status: "interrupted",
      finishedAt: null,
      startedAt: "2026-08-11T07:58:30.000001Z",
    });
    const success = job({ jobId: "a-success" });
    const failuresFor = (jobs: RefreshJob[]) =>
      unresolvedScopeFailures(details({ refresh: null, jobs }));

    expect(failuresFor([success, failure])).toEqual([failure]);
    const sameOutcomeTime = { ...success, finishedAt: failure.startedAt };
    expect(failuresFor([sameOutcomeTime, failure])).toEqual([failure]);
    expect(failuresFor([{ ...sameOutcomeTime, createdAt: "2026-08-11T07:58:01Z" }, failure])).toEqual([]);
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
      refresh: refresh({
        latestJob: liveSucceeded,
        performance: { ...refresh().intraday, lastJob: perfFailed },
      }),
      jobs: [liveSucceeded],
    });
    expect(unresolvedScopeFailures(degraded).map((item) => item.jobId)).toEqual(["perf-failed"]);

    for (const status of ["queued", "running"] as const) {
      const retry = { ...perfSucceeded, jobId: "perf-retry", status };
      const retrying = unresolvedScopeFailures({
        ...degraded,
        refresh: refresh({ latestJob: retry }),
        jobs: [retry, liveSucceeded, perfFailed],
      });
      expect(retrying.map((item) => item.jobId)).toEqual(["perf-failed"]);
    }

    const recovered = details({
      refresh: refresh({
        latestJob: perfSucceeded,
        performance: { ...refresh().intraday, lastJob: perfSucceeded },
      }),
      jobs: [perfSucceeded, liveSucceeded, perfFailed],
    });
    expect(unresolvedScopeFailures(recovered)).toEqual([]);
  });

  it("handles missing or partial details payloads without throwing", () => {
    expect(unresolvedScopeFailures(null)).toEqual([]);
    expect(unresolvedScopeFailures({} as HealthDetails)).toEqual([]);
  });
});
