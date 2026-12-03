import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

let mockLocale: "zh" | "en" = "en";

vi.mock("@/components/locale-provider", () => ({
  DEFAULT_DISPLAY_TIME_ZONE: "Europe/London",
  isValidTimeZone: () => true,
  useLocale: () => ({
    locale: mockLocale,
    timeZone: "Europe/London",
    browserTimeZone: "Europe/London",
    timeZonePreference: "Europe/London",
    setLocale: () => undefined,
    setTimeZonePreference: () => undefined,
  }),
}));

import { evaluateDeploymentVersions } from "@/lib/health";
import type { HealthDetails } from "@/lib/types";
import { HealthRuntimePanel } from "./health-runtime";

function sampleDetails(overrides: Partial<HealthDetails["health"] & { webOnly?: boolean }> = {}): HealthDetails {
  return {
    checkedAt: "2026-12-03T08:05:00Z",
    health: {
      status: "ok",
      service: "trading_max-api",
      latestRunId: "run-42",
      bootstrapError: null,
      activeJobId: null,
      writeAuthEnabled: false,
      queue: { queued: 2, running: 1, succeeded: 4, failed: 0, interrupted: 0, last_success_at: null },
      queueLanes: [
        { lane: "main", queued: 2, running: 0, oldestQueuedAgeSeconds: 185, oldestQueuedAt: "2026-12-03T08:01:55Z" },
        { lane: "live", queued: 0, running: 1, oldestQueuedAgeSeconds: null, oldestQueuedAt: null },
        { lane: "analysis", queued: 1, running: 0, oldestQueuedAgeSeconds: 42, oldestQueuedAt: "2026-12-03T08:04:18Z" },
      ],
      api: {
        version: "1.97.10",
        gitCommit: "1111222233334444555566667777888899990000",
        buildTime: "2026-12-03T07:00:00Z",
        startedAt: "2026-12-03T07:05:00Z",
      },
      web: {
        version: "1.97.10",
        gitCommit: "1111222233334444555566667777888899990000",
        buildTime: "2026-12-03T07:00:05Z",
        startedAt: "2026-12-03T07:05:01Z",
      },
      sqlite: {
        version: "3.53.1",
        sourceId: "2026-04-09 synthetic-api-sqlite",
        status: "ok",
        allowed: true,
        reason: "minimum_version_met",
      },
      worker: {
        worker_id: "worker-main",
        status: "idle",
        started_at: "2026-12-03T07:05:02Z",
        last_seen_at: "2026-12-03T08:04:55Z",
        current_job_id: null,
        worker_version: "durable-worker-lanes-v1",
        pid: 4001,
        host: "mac-studio",
        age_seconds: 5,
        healthy: true,
        version: "1.97.10",
        git_commit: "1111222233334444555566667777888899990000",
        build_time: "2026-12-03T07:00:00Z",
        lease_seconds: 300,
        sqlite: {
          version: "3.53.1",
          sourceId: "2026-04-09 synthetic-worker-sqlite",
          status: "ok",
          allowed: true,
          reason: "minimum_version_met",
        },
        lanes: [
          { lane: "main", worker_id: "worker-main", status: "idle", healthy: true, age_seconds: 5, lease_seconds: 300 },
          { lane: "live", worker_id: "worker-main-live", status: "running", healthy: true, age_seconds: 2, lease_seconds: 300 },
          { lane: "analysis", worker_id: "worker-main-analysis", status: "idle", healthy: true, age_seconds: 9, lease_seconds: 300 },
        ],
      },
      artifactAgeSeconds: 15,
      ...overrides,
    },
    readiness: null,
    refresh: null,
    jobs: [],
    errors: [],
  };
}

describe("HealthRuntimePanel", () => {
  it("renders EN and ZH component versions, SQLite identities, lease duration, lane heartbeats, and queue backlog without semicolons", () => {
    const details = sampleDetails();
    const versions = evaluateDeploymentVersions(details);

    for (const locale of ["en", "zh"] as const) {
      mockLocale = locale;
      const html = renderToStaticMarkup(
        React.createElement(HealthRuntimePanel, { details, versions }),
      );
      const visibleText = html
        .replace(/<[^>]+>/g, " ")
        .replace(/&amp;|&lt;|&gt;|&quot;|&#39;|&#x27;/g, "");
      expect(visibleText).not.toContain(";");
      expect(visibleText).not.toContain("；");
      expect(html).toContain("<table");
      expect(html).toContain('scope="col"');
      expect(html).toContain('scope="row"');
      expect(html).toContain("1.97.10");
      expect(html).toContain("1111222");
      expect(html).toContain("2026-04-09 synthetic-api-sqlite");
      expect(html).toContain("2026-04-09 synthetic-worker-sqlite");
      expect(html).toContain("300");
      expect(html).toContain("2 / 0");
      expect(html).toContain("0 / 1");
      expect(html).toContain("1 / 0");
      if (locale === "en") {
        expect(html).toContain("Main");
        expect(html).toContain("Live");
        expect(html).toContain("Analysis");
        expect(html).not.toContain("Main (main)");
        expect(html).not.toContain("Live (live)");
        expect(html).not.toContain("Analysis (analysis)");
      } else {
        expect(html).toContain("距上次心跳");
        expect(html).not.toContain("心跳间隔");
      }
    }
  });

  it("renders mismatch, stale worker, and missing metadata states clearly without fabricating zeros (P2.2, P3)", () => {
    const details = sampleDetails({
      queue: { queued: 2, running: 1, succeeded: 4, failed: 0, interrupted: 0, last_success_at: null },
      queueLanes: undefined,
      web: {
        version: "1.97.9",
        gitCommit: "aaaa1111bbbb2222cccc3333dddd4444eeee5555",
        buildTime: "2026-12-03T06:00:00Z",
        startedAt: "2026-12-03T06:05:00Z",
      },
      worker: {
        worker_id: "worker-stale",
        status: "idle",
        started_at: "2026-12-03T06:05:00Z",
        last_seen_at: "2026-12-03T07:50:00Z",
        current_job_id: null,
        worker_version: "durable-worker-v1",
        pid: 4002,
        host: "mac-studio",
        age_seconds: 900,
        healthy: false,
        version: null,
        git_commit: null,
        build_time: null,
        lease_seconds: null,
        sqlite: null,
      },
    });
    const versions = evaluateDeploymentVersions(details);
    expect(versions.status).toBe("mismatch");

    mockLocale = "en";
    const enHtml = renderToStaticMarkup(React.createElement(HealthRuntimePanel, { details, versions }));
    expect(enHtml).toContain("Version mismatch");
    expect(enHtml).toContain("Stale");
    expect(enHtml).toContain("Not reported");
    expect(enHtml).not.toContain("0 / 0");
    expect(enHtml).not.toContain("Unregistered");

    mockLocale = "zh";
    const zhHtml = renderToStaticMarkup(React.createElement(HealthRuntimePanel, { details, versions }));
    expect(zhHtml).toContain("版本不一致");
    expect(zhHtml).toContain("心跳超时");
    expect(zhHtml).toContain("未上报");
    expect(zhHtml).not.toContain("0 / 0");
    expect(zhHtml).not.toContain("未注册");
  });

  it("renders per-worker per-lane heartbeats separately while keeping queue backlog once per lane (P2.5)", () => {
    const details = sampleDetails({
      workers: [
        {
          worker_id: "worker-new",
          status: "idle",
          started_at: "2026-12-03T08:00:00Z",
          last_seen_at: "2026-12-03T08:04:55Z",
          current_job_id: null,
          worker_version: "durable-worker-lanes-v1",
          pid: 5001,
          host: "mac-studio",
          age_seconds: 5,
          healthy: true,
          version: "1.97.10",
          git_commit: "1111222233334444555566667777888899990000",
          build_time: "2026-12-03T07:00:00Z",
          lease_seconds: 300,
          sqlite: {
            version: "3.53.1",
            sourceId: "2026-04-09 synthetic-worker-sqlite",
            status: "ok",
            allowed: true,
            reason: "minimum_version_met",
          },
          lanes: [
            { lane: "main", worker_id: "worker-new", status: "idle", healthy: true, age_seconds: 5, lease_seconds: 300 },
            { lane: "live", worker_id: "worker-new-live", status: "running", healthy: true, age_seconds: 2, lease_seconds: 300 },
            { lane: "analysis", worker_id: "worker-new-analysis", status: "idle", healthy: true, age_seconds: 9, lease_seconds: 300 },
          ],
        },
        {
          worker_id: "worker-old",
          status: "idle",
          started_at: "2026-12-03T06:00:00Z",
          last_seen_at: "2026-12-03T07:35:00Z",
          current_job_id: null,
          worker_version: "durable-worker-lanes-v1",
          pid: 4001,
          host: "mac-studio",
          age_seconds: 1800,
          healthy: false,
          version: "1.97.9",
          git_commit: "bbbb222233334444555566667777888899990000",
          build_time: "2026-12-03T06:00:00Z",
          lease_seconds: 420,
          sqlite: null,
          lanes: [
            { lane: "main", worker_id: "worker-old", status: "idle", healthy: false, age_seconds: 1800, lease_seconds: 420 },
            { lane: "live", worker_id: "worker-old-live", status: "idle", healthy: false, age_seconds: 1800, lease_seconds: 420 },
            { lane: "analysis", worker_id: "worker-old-analysis", status: "idle", healthy: false, age_seconds: 1800, lease_seconds: 420 },
          ],
        },
      ],
    });
    const versions = evaluateDeploymentVersions(details);
    expect(versions.status).toBe("matched");

    mockLocale = "en";
    const html = renderToStaticMarkup(React.createElement(HealthRuntimePanel, { details, versions }));
    expect(html).toContain("worker-new");
    expect(html).toContain("worker-old");
    expect(html).toContain("5s");
    expect(html).toContain("2s");
    expect(html).toContain("9s");
    expect(html).toContain("30 min");
    expect(html).toContain("420s");
    // Global queue backlog appears once per lane across desktop table + mobile compact list (2 occurrences total).
    expect(html.match(/2 \/ 0/g)?.length).toBe(2);
    expect(html.match(/0 \/ 1/g)?.length).toBe(2);
    expect(html.match(/1 \/ 0/g)?.length).toBe(2);
  });
});
