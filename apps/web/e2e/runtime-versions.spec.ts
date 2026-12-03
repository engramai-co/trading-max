import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

const MATCHING_COMMIT = "1111222233334444555566667777888899990000";
const OTHER_COMMIT = "bbbb222233334444555566667777888899990000";

function buildPayload(overrides: Record<string, unknown> = {}) {
  const clock = (overrides.checkedAt as string | undefined) ?? "2026-12-03T08:05:00Z";
  return {
    checkedAt: clock,
    health: {
      status: "ok",
      service: "trading_max-api",
      latestRunId: "fixture",
      bootstrapError: null,
      activeJobId: null,
      writeAuthEnabled: false,
      queue: { queued: 2, running: 1, succeeded: 3, failed: 0, interrupted: 0, last_success_at: null },
      queueLanes: [
        { lane: "main", queued: 2, running: 0, oldestQueuedAgeSeconds: 185, oldestQueuedAt: "2026-12-03T08:01:55Z" },
        { lane: "live", queued: 0, running: 1, oldestQueuedAgeSeconds: null, oldestQueuedAt: null },
        { lane: "analysis", queued: 1, running: 0, oldestQueuedAgeSeconds: 42, oldestQueuedAt: "2026-12-03T08:04:18Z" },
      ],
      api: {
        version: "1.97.10",
        gitCommit: MATCHING_COMMIT,
        buildTime: "2026-12-03T07:00:00Z",
        startedAt: "2026-12-03T07:05:00Z",
      },
      web: {
        version: "1.97.10",
        gitCommit: MATCHING_COMMIT,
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
        git_commit: MATCHING_COMMIT,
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
      artifactAgeSeconds: 120,
      ...(overrides.health as Record<string, unknown> | undefined),
    },
    readiness: {
      status: "ready",
      service: "trading_max-api",
      latestRunId: "fixture",
      bootstrapError: null,
      worker: { worker_id: "worker-main", status: "idle", age_seconds: 5, healthy: true, worker_version: "durable-worker-lanes-v1" },
      queue: { queued: 2, running: 1, succeeded: 3, failed: 0, interrupted: 0 },
      ...(overrides.readiness as Record<string, unknown> | undefined),
    },
    refresh: {},
    jobs: [],
    errors: [],
  };
}

test.describe("runtime versions and worker lane telemetry", () => {
  test.skip(
    !process.env.PLAYWRIGHT_BASE_URL?.startsWith("http://127.0.0.1:"),
    "Use an isolated local preview.",
  );

  for (const locale of ["en", "zh"] as const) {
    test(`${locale} renders single-version, grace window, mixed-version alert, and accessibility cleanly`, async ({
      page,
      isMobile,
    }) => {
      await page.setViewportSize(
        isMobile ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      );
      await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
      await page.addInitScript((language) => {
        localStorage.setItem("trading_max-locale", language);
      }, locale);

      let activePayload = buildPayload();
      await page.route("**/api/backend/health/details", (route) =>
        route.fulfill({ json: activePayload }),
      );
      await page.route("**/api/backend/health/outcomes", (route) =>
        route.fulfill({ json: null }),
      );

      await page.goto("/health");
      const heading = page.getByRole("heading", {
        name: locale === "en" ? "Runtime versions and lanes" : "运行版本与队列",
      });
      const panel = page.locator("section").filter({ has: heading });
      await expect(panel).toBeVisible();
      await expect(
        panel.getByText(locale === "en" ? "Versions match" : "版本一致", { exact: true }),
      ).toBeVisible();
      const records = isMobile ? panel.locator(".mx-compact-records") : panel.locator("table");
      await expect(records.getByText("1111222").first()).toBeVisible();
      await expect(records.getByText("2026-04-09 synthetic-worker-sqlite").first()).toBeVisible();
      await expect(records.getByText(locale === "en" ? "300s" : "300 秒").first()).toBeVisible();
      await expect(records.getByText("2 / 0").first()).toBeVisible();
      if (locale === "en") {
        await expect(records.getByText("Main", { exact: true }).first()).toBeVisible();
        await expect(records.getByText("Live", { exact: true }).first()).toBeVisible();
        await expect(records.getByText("Analysis", { exact: true }).first()).toBeVisible();
      } else {
        await expect(records.getByText("距上次心跳").first()).toBeVisible();
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);

      // Rolling deploy within 30s grace window: updated api and worker share the new version while web settles.
      activePayload = buildPayload({
        checkedAt: "2026-12-03T08:00:20Z",
        health: {
          web: {
            version: "1.97.9",
            gitCommit: OTHER_COMMIT,
            buildTime: "2026-12-03T06:00:00Z",
            startedAt: "2026-12-03T07:00:00Z",
          },
          api: {
            version: "1.97.10",
            gitCommit: MATCHING_COMMIT,
            buildTime: "2026-12-03T07:00:00Z",
            startedAt: "2026-12-03T08:00:10Z",
          },
          worker: {
            worker_id: "worker-main",
            status: "idle",
            started_at: "2026-12-03T08:00:12Z",
            last_seen_at: "2026-12-03T08:00:18Z",
            current_job_id: null,
            worker_version: "durable-worker-lanes-v1",
            pid: 4001,
            host: "mac-studio",
            age_seconds: 2,
            healthy: true,
            version: "1.97.10",
            git_commit: MATCHING_COMMIT,
            build_time: "2026-12-03T07:00:00Z",
            lease_seconds: 300,
            lanes: [
              { lane: "main", worker_id: "worker-main", status: "idle", healthy: true, age_seconds: 2, lease_seconds: 300 },
              { lane: "live", worker_id: "worker-main-live", status: "running", healthy: true, age_seconds: 1, lease_seconds: 300 },
              { lane: "analysis", worker_id: "worker-main-analysis", status: "idle", healthy: true, age_seconds: 2, lease_seconds: 300 },
            ],
          },
        },
      });
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        panel.getByText(locale === "en" ? "Rolling update" : "部署切换中", { exact: true }),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
        ),
      ).toHaveCount(0);

      // Past 30s grace window: surfaces single-line mismatch warning and badge clearly.
      activePayload = buildPayload({
        checkedAt: "2026-12-03T08:01:00Z",
        health: {
          web: {
            version: "1.97.9",
            gitCommit: OTHER_COMMIT,
            buildTime: "2026-12-03T06:00:00Z",
            startedAt: "2026-12-03T07:00:00Z",
          },
          api: {
            version: "1.97.10",
            gitCommit: MATCHING_COMMIT,
            buildTime: "2026-12-03T07:00:00Z",
            startedAt: "2026-12-03T08:00:10Z",
          },
        },
      });
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        panel.getByText(locale === "en" ? "Version mismatch" : "版本不一致", { exact: true }),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
          { exact: true },
        ),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "Verify the deployment completed" : "请确认部署是否完成",
        ),
      ).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

      // Peer missing startedAt: API & worker just started 2s ago -> Rolling update, then 31s -> Version mismatch.
      activePayload = buildPayload({
        checkedAt: "2026-12-03T08:00:02Z",
        health: {
          web: {
            version: "1.97.9",
            gitCommit: OTHER_COMMIT,
            buildTime: "2026-12-03T06:00:00Z",
            startedAt: null,
          },
          api: {
            version: "1.97.10",
            gitCommit: MATCHING_COMMIT,
            buildTime: "2026-12-03T07:00:00Z",
            startedAt: "2026-12-03T08:00:00Z",
          },
          worker: {
            worker_id: "worker-main",
            status: "idle",
            started_at: "2026-12-03T08:00:00Z",
            last_seen_at: "2026-12-03T08:00:01Z",
            current_job_id: null,
            worker_version: "durable-worker-lanes-v1",
            pid: 4001,
            host: "mac-studio",
            age_seconds: 1,
            healthy: true,
            version: "1.97.10",
            git_commit: MATCHING_COMMIT,
            build_time: "2026-12-03T07:00:00Z",
            lease_seconds: 300,
            lanes: [
              { lane: "main", worker_id: "worker-main", status: "idle", healthy: true, age_seconds: 1, lease_seconds: 300 },
              { lane: "live", worker_id: "worker-main-live", status: "running", healthy: true, age_seconds: 1, lease_seconds: 300 },
              { lane: "analysis", worker_id: "worker-main-analysis", status: "idle", healthy: true, age_seconds: 1, lease_seconds: 300 },
            ],
          },
        },
      });
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        panel.getByText(locale === "en" ? "Rolling update" : "部署切换中", { exact: true }),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
        ),
      ).toHaveCount(0);

      activePayload = {
        ...activePayload,
        checkedAt: "2026-12-03T08:00:31Z",
      };
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        panel.getByText(locale === "en" ? "Version mismatch" : "版本不一致", { exact: true }),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
          { exact: true },
        ),
      ).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    });
  }

  for (const locale of ["en", "zh"] as const) {
    test(`${locale} shows dual workers' per-lane heartbeats separately, ignores stale old worker for versions, and shows missing fields as not reported`, async ({
      page,
      isMobile,
    }) => {
      await page.setViewportSize(
        isMobile ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      );
      await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
      await page.addInitScript((language) => {
        localStorage.setItem("trading_max-locale", language);
      }, locale);

      let activePayload = buildPayload({
        health: {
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
              git_commit: MATCHING_COMMIT,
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
              git_commit: OTHER_COMMIT,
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
        },
      });

      await page.route("**/api/backend/health/details", (route) =>
        route.fulfill({ json: activePayload }),
      );
      await page.route("**/api/backend/health/outcomes", (route) =>
        route.fulfill({ json: null }),
      );

      await page.goto("/health");
      const heading = page.getByRole("heading", {
        name: locale === "en" ? "Runtime versions and lanes" : "运行版本与队列",
      });
      const panel = page.locator("section").filter({ has: heading });
      await expect(panel).toBeVisible();
      // Active web, api, and worker-new match; stale worker-old must not trigger mismatch.
      await expect(
        panel.getByText(locale === "en" ? "Versions match" : "版本一致", { exact: true }),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
        ),
      ).toHaveCount(0);

      const records = isMobile ? panel.locator(".mx-compact-records") : panel.locator("table");
      await expect(records.getByText(/worker-new/).first()).toBeVisible();
      await expect(records.getByText(/worker-old/).first()).toBeVisible();
      const workerLanesRegion = isMobile
        ? records.nth(1)
        : panel.getByRole("table", {
            name: locale === "en" ? "Worker lane heartbeats" : "工作进程通道心跳",
          });
      const laneItems = isMobile
        ? workerLanesRegion.locator("dl")
        : workerLanesRegion.locator("tbody tr");
      await expect(laneItems).toHaveCount(6);
      await expect(laneItems.filter({ hasText: "worker-new" })).toHaveCount(3);
      await expect(laneItems.filter({ hasText: "worker-old" })).toHaveCount(3);
      await expect(
        laneItems.filter({ hasText: "worker-old" }).filter({
          hasText: locale === "en" ? "30 min" : "30 分钟",
        }),
      ).toHaveCount(3);
      await expect(records.getByText(locale === "en" ? "30 min" : "30 分钟").first()).toBeVisible();
      await expect(records.getByText("2 / 0")).toHaveCount(1);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);

      // Missing queueLanes & legacy worker without metadata: show Not reported, never 0 / 0 or matched, and never degrade.
      activePayload = buildPayload({
        health: {
          queueLanes: undefined,
          workers: undefined,
          worker: {
            worker_id: "worker-legacy",
            status: "idle",
            started_at: "2026-12-03T07:05:02Z",
            last_seen_at: "2026-12-03T08:04:55Z",
            current_job_id: null,
            worker_version: "durable-worker-v1",
            pid: 4003,
            host: "mac-studio",
            age_seconds: 5,
            healthy: true,
            version: null,
            git_commit: null,
            build_time: null,
            lease_seconds: null,
            sqlite: null,
          },
        },
      });
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        records.getByText(locale === "en" ? "Not reported" : "未上报").first(),
      ).toBeVisible();
      await expect(records.getByText("0 / 0")).toHaveCount(0);
      await expect(
        panel.getByText(locale === "en" ? "Versions match" : "版本一致", { exact: true }),
      ).toHaveCount(0);
      await expect(
        page.getByRole("heading", {
          name: locale === "en" ? "Your data is updating" : "正在更新你的数据",
        }),
      ).toBeVisible();
      await expect(
        page.getByText(
          locale === "en" ? "The data service needs attention" : "数据服务需要检查",
        ),
      ).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

      // Missing whole api+sqlite objects (while web and worker match) -> never Versions match, never degraded.
      activePayload = buildPayload({
        health: {
          api: undefined,
          sqlite: undefined,
        },
      });
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        records.getByText(locale === "en" ? "Not reported" : "未上报").first(),
      ).toBeVisible();
      await expect(
        panel.getByText(locale === "en" ? "Versions match" : "版本一致", { exact: true }),
      ).toHaveCount(0);
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
        ),
      ).toHaveCount(0);
      await expect(
        page.getByRole("heading", {
          name: locale === "en" ? "Your data is updating" : "正在更新你的数据",
        }),
      ).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

      // Missing whole web object (while api and worker match) -> never Versions match, never degraded.
      activePayload = buildPayload({
        health: {
          web: undefined,
        },
      });
      await page.getByRole("button", { name: locale === "en" ? "Check now" : "重新检查" }).click();
      await expect(
        panel.getByText(locale === "en" ? "Versions match" : "版本一致", { exact: true }),
      ).toHaveCount(0);
      await expect(
        page.getByText(
          locale === "en" ? "Running component versions differ" : "运行组件版本不一致",
        ),
      ).toHaveCount(0);
      await expect(
        page.getByRole("heading", {
          name: locale === "en" ? "Your data is updating" : "正在更新你的数据",
        }),
      ).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    });
  }
});
