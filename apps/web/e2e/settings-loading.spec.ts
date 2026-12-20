import { expect, test, type Page, type Route } from "@playwright/test";
import type { IntegrationOverview, IntegrationSummary } from "../lib/types";
import { requireLocalWorkstation } from "./local-workstation";

type Locale = "en" | "zh";

async function reservedPanel(page: Page, isMobile: boolean, tab: string, locale: Locale, respond: (route: Route) => Promise<void>) {
  await page.setViewportSize(isMobile ? { width: 390, height: 844 } : { width: 1440, height: 900 });
  await page.addInitScript((value) => {
    localStorage.setItem("trading_max-locale", value);
  }, locale);
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const request = tab === "assistant" ? "assistant" : tab === "automation" ? "automation" : "integrations";
  if (tab === "accounts") {
    await page.route("**/api/backend/local-workspace", (route) => route.fulfill({ json: {
      name: "Synthetic workspace", path: "/synthetic/workspace", connectedAccounts: ["invest"],
      readiness: { status: "ready", latestRunId: "synthetic-run" },
      latestFullJob: null, activeJobId: null, confirmed: true, canConfirm: false,
    } }));
  }
  await page.route("**/api/backend/settings/" + request, async (route) => {
    await held;
    return respond(route);
  });
  await page.goto(`/settings?tab=${tab}`, { waitUntil: "domcontentloaded" });
  const panel = page.getByRole("tabpanel");
  try {
    await expect(panel.getByRole("status").filter({ hasText: /Loading|正在读取数据/ })).toBeVisible();
  } catch (error) {
    release();
    throw error;
  }
  const before = (await panel.boundingBox())!.height;
  release();
  await expect(panel.locator("section").first()).toBeVisible();
  await expect(panel.getByRole("status").filter({ hasText: /Loading|正在读取数据/ })).toHaveCount(0);
  if (tab === "accounts") {
    await expect(panel.getByRole("button", { name: /Choose CFD activity CSV file|选择 CFD 活动 CSV 文件/ })).toBeVisible();
  }
  const after = (await panel.boundingBox())!.height;
  const panels = await panel.locator(":scope > section").evaluateAll((sections) => sections.map((el) => el.getBoundingClientRect().height));
  return { before, after, panels };
}

function expectReserved(before: number, after: number, panels: number[]) {
  expect(Math.abs(before - after), `loading=${before}px, loaded=${after}px, sections=${panels.join(",")}`).toBeLessThanOrEqual(6);
}

function connectedAccounts(lastTestAt: string | null): IntegrationSummary[] {
  return (["invest", "isa"] as const).map((profile) => ({
    integrationId: `synthetic-${profile}`, provider: "trading212", profile, enabled: true, configured: true,
    model: null, baseUrl: null, credentialFingerprint: "synthetic", needsSecret: false,
    lastTestAt, lastTestStatus: lastTestAt ? "succeeded" : "untested", lastErrorCode: null,
    revision: 1, updatedAt: "2026-01-01T00:00:00Z",
  }));
}

for (const tab of ["accounts", "models", "assistant", "automation", "preferences"] as const) {
  for (const locale of ["en", "zh"] as const) {
    const layout = { accounts: "@mac-mobile", models: "@mac-desktop" };
    const tag = locale === "en" && (tab === "accounts" || tab === "models") ? layout[tab] : [];
    test(`Settings review reserves the ${tab} panel on first load in ${locale}`, { tag }, async ({ page, isMobile }) => {
      test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a synthetic web preview.");
      const { before, after, panels } = await reservedPanel(page, isMobile, tab, locale, (route) => route.continue());
      expectReserved(before, after, panels);
    });
  }
}

for (const tested of ["untested", "tested"] as const) {
  for (const locale of ["en", "zh"] as const) {
    test(`Settings review reserves the accounts panel for ${tested} connected accounts in ${locale}`, { tag: locale === "en" ? "@mac-mobile" : [] }, async ({ page, isMobile, request }) => {
      test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a synthetic web preview.");
      const overview = await (await request.get("/api/backend/settings/integrations")).json() as IntegrationOverview;
      overview.integrations = [
        ...overview.integrations.filter((item) => item.provider !== "trading212"),
        ...connectedAccounts(tested === "tested" ? "2026-09-18T09:30:00Z" : null),
      ];
      const { before, after, panels } = await reservedPanel(page, isMobile, "accounts", locale, (route) => route.fulfill({ json: overview }));
      expectReserved(before, after, panels);
    });
  }
}

for (const locale of ["en", "zh"] as const) {
  test(`Settings review reserves local onboarding in ${locale}`, async ({ page, isMobile, request }) => {
    await requireLocalWorkstation(request);
    await page.setViewportSize(isMobile ? { width: 390, height: 844 } : { width: 1440, height: 900 });
    await page.addInitScript((value) => {
      localStorage.setItem("trading_max-locale", value);
    }, locale);

    const integrations = Promise.withResolvers<void>();
    const status = Promise.withResolvers<void>();
    await page.route("**/api/backend/settings/integrations", async (route) => {
      await integrations.promise;
      return route.continue();
    });
    await page.route("**/api/backend/local-workspace", async (route) => {
      await status.promise;
      return route.fulfill({ json: {
        name: "Synthetic workspace", path: "/synthetic/workspace", connectedAccounts: [],
        readiness: { status: "not_ready" },
        latestFullJob: null, activeJobId: null, confirmed: false, canConfirm: false,
      } });
    });
    await page.goto("/settings?tab=accounts&onboarding=1", { waitUntil: "domcontentloaded" });
    const panel = page.getByRole("tabpanel");
    const loading = panel.getByRole("status").filter({ hasText: /Loading|正在读取(?:数据|本地工作区状态)/ }).first();
    const height = async () => (await panel.boundingBox())!.height;
    let before: number;
    let afterIntegrations: number;
    try {
      await expect(loading).toBeVisible();
      before = await height();
      integrations.resolve();
      await expect(panel.getByRole("heading", { name: /Trading.212 accounts|Trading.212 账户/ })).toBeVisible();
      await expect(loading).toBeVisible();
      afterIntegrations = await height();
    } finally {
      integrations.resolve();
      status.resolve();
    }
    await expect(panel.getByRole("heading", { name: /Set up your local workspace|开始使用你的本地工作区/ })).toBeVisible();
    const loaded = await height();
    const panelHeights = await panel.locator(":scope > section").evaluateAll((sections) => sections.map((el) => el.getBoundingClientRect().height));
    expect(Math.max(Math.abs(before - loaded), Math.abs(afterIntegrations - loaded)),
      `integrations=${before}px, status=${afterIntegrations}px, loaded=${loaded}px, sections=${panelHeights.join(",")}`,
    ).toBeLessThanOrEqual(6);
  });
}
