import { expect, test, type APIRequestContext } from "@playwright/test";

const currentRun = "synthetic-confirmed-run";
const state = {
  name: "Synthetic workspace", path: "synthetic-workspace",
  connectedAccounts: ["invest"], latestFullJob: null, activeJobId: null,
  canConfirm: true, confirmed: false,
  readiness: { status: "ready", latestRunId: currentRun },
};

async function requireLocalWorkstation(request: APIRequestContext) {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a synthetic local web preview.");
  test.skip(
    (process.env.TRADING_MAX_DEPLOYMENT_MODE ?? "").trim().toLowerCase() === "personal_tailnet",
    "Local first-sync onboarding is disabled in personal_tailnet mode.",
  );
  const response = await request.get("/api/backend/settings/integrations");
  const overview = response.ok() ? (await response.json() as { deploymentMode?: string }) : null;
  test.skip(
    overview?.deploymentMode !== "local_workstation",
    "Requires a local_workstation backend.",
  );
}

test("indeterminate first sync keeps its native progress cycle under reduced motion", async ({ page, request, browserName }) => {
  await requireLocalWorkstation(request);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.route("**/api/backend/local-workspace", route => route.fulfill({ json: {
    ...state, activeJobId: "synthetic-first-sync", canConfirm: false, readiness: { status: "not_ready" },
  } }));
  await page.goto("/settings?tab=accounts&onboarding=1");
  const progress = page.getByRole("progressbar", { name: "Sync progress" });
  await expect(progress).toBeVisible();
  await expect(progress).not.toHaveAttribute("value");

  const pseudo = browserName === "firefox" ? "::-moz-progress-bar" : "::-webkit-progress-value";
  for (const [reducedMotion, duration] of [["no-preference", "1.5s"], ["reduce", "10s"]] as const) {
    await page.emulateMedia({ reducedMotion });
    const animation = await progress.evaluate((element, fill) => {
      const properties = ["animation-name", "animation-duration", "animation-iteration-count"];
      const result: Record<string, string> = {};
      function collect(rules: CSSRuleList) {
        for (const rule of rules) {
          if (rule instanceof CSSMediaRule && !matchMedia(rule.conditionText).matches) continue;
          if (rule instanceof CSSStyleRule && rule.selectorText.endsWith(fill) && element.matches(rule.selectorText.slice(0, -fill.length))) {
            for (const name of properties) {
              const value = rule.style.getPropertyValue(name);
              if (value) result[name] = value;
            }
          }
          if ("cssRules" in rule) collect(rule.cssRules as CSSRuleList);
        }
      }
      for (const sheet of document.styleSheets) collect(sheet.cssRules);
      return result;
    }, pseudo);
    expect(animation).toEqual({
      "animation-name": "tm-sync-indeterminate", "animation-duration": duration, "animation-iteration-count": "infinite",
    });
  }
});

test("idle local setup announces a failed poll and successful retry with cached status", async ({ page, request }) => {
  await requireLocalWorkstation(request);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  const idle = { ...state, canConfirm: false, readiness: { status: "not_ready" } };
  let available = true;
  await page.route("**/api/backend/local-workspace", (route) => available
    ? route.fulfill({ json: idle })
    : route.fulfill({ status: 503 }));
  await page.goto("/settings?tab=accounts&onboarding=1");
  const panel = page.getByRole("tabpanel", { name: "Accounts & data" });
  const start = panel.getByRole("button", { name: "Start first sync" });
  const failure = panel.getByRole("status").filter({ hasText: "Workspace status could not be refreshed." });
  const recovery = panel.getByRole("status").filter({ hasText: "Set up your local workspace · Data is available again." });
  await expect(start).toBeEnabled();
  await expect(recovery).toHaveCount(0);

  available = false;
  const warning = panel.getByRole("note").filter({ hasText: "Workspace status could not be refreshed." });
  await expect(warning).toBeVisible();
  await expect(start).toBeDisabled();
  await expect(failure).toHaveCount(1);
  const announcer = await failure.elementHandle();
  await expect(recovery).toHaveCount(0);

  const retry = warning.getByRole("button", { name: "Retry", exact: true });
  await expect(retry).toBeEnabled();
  available = true;
  await retry.click();
  await expect(start).toBeEnabled();
  await expect(warning).toHaveCount(0);
  await expect(recovery).toHaveCount(1);
  await expect(failure).toHaveCount(0);
  expect(await recovery.evaluate((element, original) => element === original, announcer)).toBe(true);
});

for (const trigger of ["retry", "reconnect"] as const) {
  test(`first-sync balance ${trigger} announces recovery only after validating the run`, async ({ page, request, context }) => {
    await requireLocalWorkstation(request);
    let balanceRun = "synthetic-wrong-run";
    let reads = 0;
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.route("**/api/backend/local-workspace", route => route.fulfill({ json: state }));
    await page.route("**/api/backend/dashboard/lens/overview?detail=summary", route => {
      reads += 1;
      return route.fulfill({ json: {
        runId: balanceRun, totalValueGbp: 2_050,
        accounts: [{ code: "A", isInvestable: true, totalValueGbp: 2_050 }],
      } });
    });
    await page.goto("/settings?tab=accounts&onboarding=1");
    const setup = page.locator(".mx-panel").filter({ has: page.getByRole("heading", { name: "Set up your local workspace", exact: true }) }).first();
    const retry = setup.getByRole("button", { name: "Try again" });
    const recovered = page.getByRole("status").filter({ hasText: "Data is available again." });
    await expect(retry).toBeVisible();
    const rejected = reads;
    await retry.click();
    await expect.poll(() => reads).toBe(rejected + 2);
    await expect(retry).toBeVisible();
    await expect(setup.getByRole("checkbox")).toHaveCount(0);
    await expect(setup.getByRole("status").filter({ hasText: "Balance check · Data is temporarily unavailable" })).toHaveCount(1);
    await expect(recovered).toHaveCount(0);

    balanceRun = currentRun;
    if (trigger === "retry") {
      await retry.click();
    } else {
      await context.setOffline(true);
      await expect.poll(() => page.evaluate(() => navigator.onLine)).toBe(false);
      await context.setOffline(false);
    }
    await expect(setup.getByText("£2,050.00")).toBeVisible();
    await expect(recovered).toHaveCount(1);
    await expect(recovered).toHaveText("Balance check · Data is available again.");
    await expect(retry).toHaveCount(0);
  });
}

test("first-sync panel sits at the top of Accounts & data without health links or App copy and hides after confirmation", async ({ page, request }) => {
  await requireLocalWorkstation(request);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  let confirmed = false;
  await page.route("**/api/backend/local-workspace", route => route.fulfill({ json: {
    ...state,
    confirmed,
    canConfirm: !confirmed,
    latestFullJob: {
      jobId: "synthetic-full-job",
      scope: "all",
      skipSync: false,
      trigger: "on_demand",
      status: "succeeded",
      createdAt: "2026-11-26T00:00:00Z",
      snapshotRunId: currentRun,
      stages: [],
    },
  } }));
  await page.route("**/api/backend/local-workspace/confirm", route => {
    confirmed = true;
    return route.fulfill({ json: { ...state, confirmed: true, canConfirm: false } });
  });
  await page.route("**/api/backend/dashboard/lens/overview?detail=summary", route => route.fulfill({ json: {
    runId: currentRun, totalValueGbp: 2_050,
    accounts: [{ code: "A", isInvestable: true, totalValueGbp: 2_050 }],
  } }));

  await page.goto("/settings?tab=accounts");
  const panel = page.getByRole("tabpanel", { name: "Accounts & data" });
  const setup = panel.locator("#local-onboarding");
  await expect(setup).toBeVisible();
  const headings = await panel.locator("section.mx-panel h2").allTextContents();
  expect(headings[0]).toBe("Set up your local workspace");
  expect(headings[1]).toMatch(/Trading.212 accounts/);
  await expect(setup.locator('a[href*="/health"]')).toHaveCount(0);
  await expect(setup).not.toContainText(/View sync details|while the App is open|keep the App open/);

  await setup.getByRole("checkbox", { name: /account values are plausible/ }).check();
  await setup.getByRole("button", { name: "Finish setup", exact: true }).click();
  await expect(setup).toHaveCount(0);

  await page.reload();
  await expect(panel.getByRole("heading", { name: /Trading.212 accounts/ })).toBeVisible();
  await expect(panel.locator("#local-onboarding")).toHaveCount(0);
});

test("a failed setup chunk leaves Settings accounts mounted and can be retried", async ({ page, request }) => {
  await requireLocalWorkstation(request);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.route("**/api/backend/local-workspace", route => route.fulfill({ json: {
    ...state, canConfirm: false, readiness: { status: "not_ready" },
  } }));
  let blockSetup = true;
  let blocked = 0;
  await page.route("**/_next/static/chunks/*.js", async route => {
    const response = await route.fetch();
    if (blockSetup && (await response.text()).includes('"Start first sync"')) {
      blocked += 1;
      return route.abort();
    }
    await route.fulfill({ response });
  });

  await page.goto("/settings?tab=preferences");
  await page.getByRole("tab", { name: "Accounts & data" }).click();
  const accounts = page.getByRole("heading", { name: /Trading.212 accounts/ });
  await expect(accounts).toBeVisible();
  const accountHeading = await accounts.elementHandle();
  const setup = page.locator("#local-onboarding");
  await expect(setup).toContainText("Local workspace setup could not be loaded.");
  expect(blocked).toBeGreaterThan(0);

  blockSetup = false;
  await setup.getByRole("button", { name: "Try again" }).click();
  await expect(setup.getByRole("heading", { name: "Set up your local workspace" })).toBeVisible();
  await expect(setup.getByRole("button", { name: "Start first sync" })).toBeEnabled();
  expect(await accounts.evaluate((node, original) => node === original, accountHeading)).toBe(true);
});
