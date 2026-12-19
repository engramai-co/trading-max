import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

test.describe("settings data updates and scheduled runs", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");

  test("an empty job log coexists with schedules and links to update schedule preferences", async ({ page, isMobile }) => {
    if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    const queue = { queued: 0, running: 0 };
    await page.route("**/api/backend/health/details", (route) => route.fulfill({ json: {
      checkedAt: "2026-11-15T00:00:00Z",
      health: { service: "trading_max-api", status: "ok", latestRunId: "synthetic-existing-snapshot", queue },
      refresh: {}, jobs: [], errors: [],
    } }));
    await page.goto("/settings?tab=accounts");
    await expect(page.getByRole("heading", { name: "Update data" })).toBeVisible();
    await expect(page.getByText("No update jobs recorded")).toBeVisible();
    await expect(page.getByText("Your data service is ready")).toHaveCount(0);
    await page.getByText("What each schedule updates", { exact: true }).click();
    await expect(page.getByText(/calculate returns, drawdowns and risk from reconciled account history/)).toBeVisible();
    await page.getByRole("link", { name: "Manage schedule" }).click();
    await expect(page.getByRole("link", { name: "See the schedule and update history" })).toBeVisible();
    await expect(page.getByText(/calculate returns, drawdowns and risk from reconciled account history/)).toHaveCount(0);
  });

  test("an empty local workspace keeps the first-sync setup gate in Update data", async ({ page }) => {
    await mockHealth(page, () => ({
      checkedAt: "2026-11-18T08:00:00Z",
      health: { service: "trading_max-api", status: "degraded", latestRunId: null, queue: { queued: 0, running: 0 } },
      refresh: {},
      jobs: [],
      errors: [],
    }));
    await page.goto("/settings?tab=accounts");
    const setupLink = page.getByRole("link", { name: "Continue account setup", exact: true });
    await expect(setupLink).toBeVisible();
    await expect(setupLink).toHaveAttribute("href", "/settings?tab=accounts&onboarding=1");
    await expect(page.getByRole("button", { name: "Start update", exact: true })).toHaveCount(0);
    await expect(page.getByText("Update history starts after setup")).toBeVisible();
  });

  test("a delayed or timed-out research directory still names the requested listing", async ({ page, isMobile }) => {
    if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    await page.route("**/api/backend/research/shell", async (route) => {
      await gate;
      await route.fulfill({ status: 504, json: {} });
    });
    await page.goto("/research?ticker=SYNTH");
    await expect(page.getByRole("heading", { name: "SYNTH", exact: true })).toBeVisible();
    release();
    await expect(page.getByRole("heading", { name: "Data request timed out" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "SYNTH", exact: true })).toBeVisible();
  });

  test("the first update-data read failure is announced without moving focus", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    await page.route(healthRoute, async (route) => {
      await gate;
      await route.fulfill({ status: 503, json: {} });
    });
    await page.goto("/settings?tab=accounts");
    const tab = page.getByRole("tab", { name: "Accounts & data", exact: true });
    await expect(tab).toBeVisible();
    await tab.focus();
    release();
    const updates = page.locator("#data-updates");
    await expect(updates.getByRole("heading", { name: "Data is temporarily unavailable" })).toBeVisible();
    await expect(updates.getByRole("status").filter({ hasText: "Data is temporarily unavailable" })).toHaveCount(1);
    await expect(tab).toBeFocused();
  });

  test("a failed CFD review outside the history list stays visible until its retry succeeds", async ({ page }) => {
    const failed = { ...failedJob, scope: "cfd", trigger: "on_demand", error: "Synthetic CFD review failure" };
    const completed = { ...failed, jobId: "retry", createdAt: "2026-11-18T07:59:00Z", status: "succeeded", error: null };
    const jobs = Array.from({ length: 12 }, (_, index) => ({
      ...completed, jobId: `live-${index}`, scope: "live", trigger: "live",
    }));
    let latestTerminalJobs = [failed, jobs[0]];
    await mockHealth(page, () => healthFixture({ jobs, latestTerminalJobs }));
    await page.goto("/settings?tab=accounts");

    await expect(page.getByRole("heading", { name: "Next scheduled updates" })).toBeVisible();
    await expect(page.getByText("Account data service")).toHaveCount(0);
    await expect(page.getByText("Scopes needing attention: CFD review", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "View issue", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Update task details" });
    await dialog.locator("summary").filter({ hasText: "Technical details" }).press("Enter");
    await expect(dialog.locator("code")).toHaveText(failed.error);
    await expect(dialog.locator("code")).toBeVisible();
    await expect(dialog.getByText(/No stage details were recorded/)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(page.getByRole("button", { name: "View issue", exact: true })).toBeFocused();

    latestTerminalJobs = [completed, jobs[0]];
    await page.evaluate(() => window.dispatchEvent(new Event("visibilitychange")));
    await expect(page.getByRole("button", { name: "View issue", exact: true })).toHaveCount(0);
  });

  test("missing schedule and history show unavailable notices and recover on refetch", async ({ page }) => {
    let probesDown = true;
    await mockHealth(page, () => {
      const payload = healthFixture();
      return {
        ...payload,
        refresh: probesDown ? null : { performance: { enabled: false, nextRunAt: null } },
        errors: probesDown ? [
          { scope: "refresh", status: 503, detail: "refresh probe unavailable" },
          { scope: "jobs", status: 503, detail: "jobs probe unavailable" },
        ] : [],
      };
    });

    await page.goto("/settings?tab=accounts");
    const schedule = page.locator("section.mx-panel").filter({
      has: page.getByRole("heading", { name: "Next scheduled updates" }),
    });
    const history = page.locator("section.mx-panel").filter({
      has: page.getByRole("heading", { name: "Update history" }),
    });
    await expect(schedule.getByText("Scheduled updates are temporarily unavailable.", { exact: true })).toBeVisible();
    await expect(history.getByText("Update history is temporarily unavailable.", { exact: true })).toBeVisible();
    await expect(history.getByText("No update jobs recorded")).toHaveCount(0);
    await expect(history.getByLabel("Filter task status")).toHaveCount(0);

    probesDown = false;
    await page.evaluate(() => window.dispatchEvent(new Event("visibilitychange")));
    await expect(history.getByText("No update jobs recorded")).toBeVisible();
    const performance = schedule.locator("dl > div").filter({ has: page.getByText("Performance", { exact: true }) });
    await expect(performance.locator("dd")).toHaveText("Disabled");
  });

  test("background polling preserves focus without operational banners", async ({ page }) => {
    await page.clock.install();
    let requests = 0;
    const auto = Promise.withResolvers<void>();
    await mockHealth(page, async () => {
      requests++;
      if (requests > 1) await auto.promise;
      return healthFixture();
    });
    await page.goto("/settings?tab=accounts");
    const startUpdate = page.getByRole("button", { name: "Start update", exact: true });
    await expect(startUpdate).toBeVisible();
    await startUpdate.focus();

    const beforePoll = requests;
    const response = page.waitForResponse(healthRoute);
    await page.clock.fastForward(5_100);
    expect(requests).toBe(beforePoll);
    await page.clock.fastForward(25_000);
    await expect.poll(() => requests).toBe(beforePoll + 1);
    await expect(startUpdate).toBeEnabled();
    await expect(startUpdate).toBeFocused();
    auto.resolve();
    await response;
    await expect(startUpdate).toBeFocused();
  });

  test("long job and stage diagnostics wrap at 320 px and double in size with text scaling", async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 640 });
    const jobError = "Synthetic research mismatch: " + "x".repeat(260);
    const stageError = "unbroken_stage_" + "y".repeat(260);
    const job = {
      ...failedJob,
      error: jobError,
      stages: [{
        name: "accounts.performance",
        status: "failed",
        startedAt: failedJob.startedAt,
        finishedAt: failedJob.finishedAt,
        error: stageError,
      }],
    };
    await mockHealth(page, () => healthFixture({ jobs: [job], latestTerminalJobs: [job] }));

    await page.goto("/settings?tab=accounts");
    await page.getByRole("button", { name: "View issue", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Update task details" });
    const disclosures = dialog.locator("summary").filter({ hasText: "Technical details" });
    await disclosures.nth(0).press("Enter");
    await disclosures.nth(1).press("Space");
    const diagnostics = dialog.locator("code");
    await expect(diagnostics).toHaveText([jobError, stageError]);
    const fonts = () => diagnostics.evaluateAll((nodes) => nodes.map((node) => parseFloat(getComputedStyle(node).fontSize)));
    const overflow = () => dialog.evaluate((el) => el.scrollWidth > el.clientWidth ||
      [...el.querySelectorAll("code")].some((code) => code.scrollWidth > code.clientWidth));
    const originalFonts = await fonts();
    expect(await overflow()).toBe(false);
    await page.evaluate(() => Promise.all(document.getAnimations()
      .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
      .map((animation) => animation.finished.catch(() => undefined))));
    expect((await new AxeBuilder({ page }).include('[role="dialog"]').analyze()).violations).toEqual([]);

    await page.evaluate(() => {
      document.documentElement.style.fontSize = "200%";
    });
    expect(await fonts()).toEqual(originalFonts.map((size) => size * 2));
    expect(await overflow()).toBe(false);
  });

  test("task links resolve older records and explain when a record is unavailable", async ({ page }) => {
    await mockHealth(page, () => healthFixture());
    const taskRoute = "**/api/backend/health/task?job=*";
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    await page.route(taskRoute, async (route) => {
      await gate;
      if (new URL(route.request().url()).searchParams.get("job") !== "old-performance") {
        return route.fulfill({ status: 404, json: {} });
      }
      await route.fulfill({ json: { ...failedJob, jobId: "old-performance" } });
    });

    await page.goto("/health?job=old-performance");
    await expect(page).toHaveURL(/\/settings\?tab=accounts&job=old-performance$/);
    const dialog = page.getByRole("dialog", { name: "Update task details" });
    await expect(dialog.locator(".mx-loading-message")).toHaveText("Loading data…");
    release();
    await expect(dialog.getByRole("heading", { name: "Performance" })).toBeVisible();
    await expect(dialog.getByText("No stage details were recorded.", { exact: false })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("button", { name: "Start update", exact: true })).toBeFocused();

    await page.goto("/settings?tab=accounts&job=missing-performance");
    await expect(dialog.locator("[data-cited-missing]")).toHaveText("Cited update task unavailable");
    await expect(dialog.getByRole("heading", { name: "Performance" })).toHaveCount(0);
  });

  test("a delayed missing task is announced inside the sheet without moving focus", async ({ page }) => {
    await mockHealth(page, () => healthFixture());
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    await page.route("**/api/backend/health/task?job=missing-performance", async (route) => {
      await gate;
      await route.fulfill({ status: 404, json: {} });
    });

    await page.goto("/settings?tab=accounts&job=missing-performance");
    const dialog = page.getByRole("dialog", { name: "Update task details" });
    const status = dialog.locator('[role="status"][aria-atomic="true"]');
    const close = dialog.getByRole("button", { name: "Close task details" });
    await expect(dialog.locator(".mx-loading-message")).toHaveText("Loading data…");
    await expect(status).toHaveText("");
    await close.focus();
    release();

    await expect(dialog.locator("[data-cited-missing]")).toHaveText("Cited update task unavailable");
    await expect(status).toHaveText("Cited update task unavailable");
    await expect(close).toBeFocused();
    await expect(dialog).toBeVisible();
  });

  test("history keyboard filtering and scope selection preserve update actions", async ({ page }) => {
    const routine = {
      ...failedJob, status: "succeeded", scope: "live", trigger: "live", error: null,
    };
    const queued = {
      ...failedJob, jobId: "enqueued", trigger: "on_demand", status: "queued", error: null, startedAt: null, finishedAt: null,
    };
    let started = false;
    await mockHealth(page, () => {
      const fixture = healthFixture({ latestTerminalJobs: [failedJob], jobs: started ? [queued] : [
        failedJob,
        { ...routine, jobId: "live-new" },
        { ...routine, jobId: "live-old", createdAt: "2026-11-18T07:54:00Z" },
      ] });
      if (started) fixture.health.queue.queued = 1;
      return fixture;
    });
    await page.route("**/api/backend/refresh", async (route) => {
      expect(route.request().postDataJSON()).toEqual({ scope: "performance", skipSync: false, tickers: [] });
      started = true;
      await route.fulfill({ status: 202, json: queued });
    });

    await page.goto("/settings?tab=accounts");
    const rows = page.locator(".mx-job-row");
    await expect(rows).toHaveCount(2);
    const expand = page.getByRole("button", { name: "Show every update" });
    await expand.press("Space");
    await expect(rows).toHaveCount(3);
    await page.getByRole("button", { name: "Combine repeated successes" }).press("Enter");
    await expect(rows).toHaveCount(2);

    const filter = page.getByRole("combobox", { name: "Filter task status" });
    await filter.press("ArrowDown");
    await page.getByRole("option", { name: "Failed", exact: true }).click();
    await expect(filter).toHaveAttribute("aria-expanded", "false");
    await expect(rows).toHaveCount(1);
    await rows.first().press("Enter");
    const dialog = page.getByRole("dialog", { name: "Update task details" });
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "Prepare another update with this scope" }).press("Enter");
    await expect(dialog).toHaveCount(0);
    const scope = page.getByRole("combobox", { name: "Update scope" });
    await expect(scope).toHaveText("Performance");
    await scope.press("ArrowDown");
    await expect(page.getByRole("listbox", { name: "Update scope" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(scope).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(page.getByRole("button", { name: "Start update" })).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(scope).toBeFocused();

    await page.getByRole("button", { name: "Start update" }).press("Enter");
    await expect(dialog.getByRole("progressbar", { name: "Update stage progress" })).toBeAttached();
    await expect(dialog.getByText("The task is queued.", { exact: false })).toBeVisible();
  });
});

const healthRoute = "**/api/backend/health/details";
test("a failed background poll retains task stages without showing operational poll banners", async ({ page }) => {
  await page.clock.install();
  let failing = false;
  const job = { ...failedJob, stages: [{ name: "publish", status: "failed", error: "Synthetic failure" }] };
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.route(healthRoute, (route) => route.fulfill(failing
    ? { status: 503, json: {} } : { json: healthFixture({ jobs: [job], latestTerminalJobs: [job] }) }));
  await page.goto("/settings?tab=accounts&job=perf-fail");
  const dialog = page.getByRole("dialog", { name: "Update task details" });
  await expect(dialog.locator(".mx-stage-list > li")).toHaveCount(1);
  failing = true;
  await page.clock.runFor(32_000);
  await expect(dialog.locator(".mx-stage-list > li")).toHaveCount(1);
  await expect(dialog.getByText("Data is temporarily unavailable")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("heading", { name: "Update history" })).toBeVisible();
  await expect(page.getByText("Last successful check", { exact: false })).toHaveCount(0);
  await expect(page.getByText("Data is temporarily unavailable")).toHaveCount(0);
});

const failedJob = {
  jobId: "perf-fail",
  scope: "performance",
  trigger: "performance",
  skipSync: true,
  status: "failed",
  createdAt: "2026-11-18T07:55:00Z",
  startedAt: "2026-11-18T07:55:01Z",
  finishedAt: "2026-11-18T07:55:10Z",
  snapshotRunId: null,
  error: "Synthetic performance timeout",
  stages: [] as object[],
};

function healthFixture(overrides: { jobs?: object[]; latestTerminalJobs?: object[] } = {}) {
  const queue = { queued: 0, running: 0 };
  return {
    checkedAt: "2026-11-18T08:00:00Z",
    health: { service: "trading_max-api", status: "ok", latestRunId: "synthetic-run", queue },
    refresh: {},
    jobs: [],
    latestTerminalJobs: [],
    errors: [],
    ...overrides,
  };
}

async function mockHealth(page: Page, getFixture: () => object | Promise<object>) {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.route(healthRoute, async (route) => route.fulfill({ json: await getFixture() }));
}
