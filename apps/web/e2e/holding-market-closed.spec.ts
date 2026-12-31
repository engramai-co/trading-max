import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { prepareHistory } from "../lib/portfolio/prepared";
import type { AccountSummary, Holding } from "../lib/types";

const day = "2026-11-26";
const brokerAsOf = day + "T17:30:00Z";
const us: Holding = {
  ticker: "SYNUS", researchTicker: "SYNUS", name: "Synthetic US stock", account: "A", listingMarket: "US",
  isFund: false, quantity: 2, currentPrice: 25, priceCurrency: "USD",
  currentValueGbp: 40, costGbp: 35, pnlGbp: 5, pnlPct: 1 / 7, allocationPct: 0.5,
  dilutedCostGbp: null, dilutedCostPerShareGbp: null, dilutedCostPerShareNative: null,
  dilutedCostCurrency: "USD", snapshotFxRateNativePerGbp: 1.25, fxImpactGbp: -3.25,
  dayChangeClosedOn: day, dayChangeGbp: null, dayChangePct: null,
};
const uk: Holding = {
  ...us, ticker: "SYNUK", researchTicker: "SYNUK.L", name: "Synthetic London fund", isFund: true, listingMarket: "LSE",
  priceCurrency: "GBP", fxImpactGbp: 0, dayChangeClosedOn: undefined, dayChangeDate: day, dayChangeGbp: 0, dayChangePct: 0,
};
const lens = {
  view: "overview", generatedAt: brokerAsOf, researchAsOf: "",
  runId: "synthetic-closed-market", dataRevision: "synthetic", brokerAsOf, holdings: [us, uk],
  totalValueGbp: 80, totalInvestedGbp: 80, totalCashGbp: 0, totalUnrealizedPnlGbp: 10,
  accounts: [{ code: "A", isInvestable: true, totalValueGbp: 80, investedGbp: 80, unrealizedPnlGbp: 10, asOf: brokerAsOf }],
};
const history = prepareHistory(lens, { range: "1D", scope: "total" }).chart;
const accessible = "该上市交易所休市";

async function syntheticHoldings(page: Page, snapshot: typeof lens = lens) {
  await page.clock.setFixedTime(new Date(brokerAsOf));
  await page.route("**/api/backend/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const json = path.includes("/dashboard/lens/") ? snapshot
      : path.endsWith("/dashboard/history") ? history
        : path.endsWith("/health") ? { service: "trading_max-api", status: "ok", latestRunId: snapshot.runId }
          : path.endsWith("/profile") ? { accountLabels: {} }
            : path.endsWith("/refresh/attention") ? { checkedAt: brokerAsOf, issues: [] } : {};
    return route.fulfill({ json });
  });
}

async function summaryOf(page: Page, value: number, pnl: number, width: number) {
  const holding: Holding = { ...us, quantity: 200, currentValueGbp: value, costGbp: value - pnl, pnlGbp: pnl, pnlPct: pnl / (value - pnl), allocationPct: 1 };
  await syntheticHoldings(page, {
    ...lens, holdings: [holding], totalValueGbp: value, totalInvestedGbp: value, totalUnrealizedPnlGbp: pnl,
    accounts: [{ code: "A", isInvestable: true, totalValueGbp: value, investedGbp: value, unrealizedPnlGbp: pnl, asOf: brokerAsOf }],
  });
  await page.setViewportSize({ width, height: 844 });
  await page.goto("/holdings?account=A");
  const grid = page.locator(".mx-holdings-summary > .mx-metric-grid");
  const figures = grid.locator(".mx-number-value");
  await expect(figures).toHaveCount(3);
  return { grid, figures };
}

const lines = (node: Element) => {
  const range = document.createRange();
  range.selectNodeContents(node);
  return new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size;
};

test.describe("the phone Holdings summary", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  test.beforeEach(({ isMobile }) => test.skip(!isMobile, "The summary figures share one line only on phones."));

  test("never splits a loss from its minus sign", async ({ page }) => {
    const { figures } = await summaryOf(page, 24389.66, -2351.19, 390);
    await expect(figures.nth(1)).toHaveText(/^[-\u2212]£2,351\.19$/);
    for (const figure of await figures.all()) expect(await figure.evaluate(lines)).toBe(1);
  });

  test("moves a figure too wide to share the line below the others, whole", async ({ page }) => {
    const { figures } = await summaryOf(page, 24389660, -12351119.19, 390);
    await expect(figures.nth(1)).toHaveText(/^[-\u2212]£12,351,119\.19$/);
    const invested = (await figures.nth(0).boundingBox())!;
    const loss = (await figures.nth(1).boundingBox())!;
    expect(loss.y).toBeGreaterThanOrEqual(invested.y + invested.height - 1);
    for (const figure of await figures.all()) expect(await figure.evaluate(lines)).toBe(1);
  });

  test("keeps a figure wider than the whole line inside the summary", async ({ page }) => {
    const { grid, figures } = await summaryOf(page, 24389660, -12351119.19, 320);
    await page.addStyleTag({ content: ".mx-holdings-summary .mx-number { font-size: 40px !important; }" });
    const bounds = (await grid.boundingBox())!;
    for (const figure of await figures.all()) {
      const box = (await figure.boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(bounds.x - 1);
      expect(box.x + box.width).toBeLessThanOrEqual(bounds.x + bounds.width + 1);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  });
});

test("retained position prices and balances show their own observation times", async ({page,isMobile}) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await syntheticHoldings(page);
  await page.setViewportSize(isMobile ? {width:390,height:844} : {width:1440,height:900});
  const positionAt = day+"T15:00:00Z";
  await page.route("**/dashboard/lens/holdings-positions?**", route => route.fulfill({json: {
    ...lens, positionAsOf:{A:positionAt},
  }}));
  await page.goto("/holdings?account=A&snapshotId="+lens.runId+"&evidence=list_holdings");
  const position = isMobile ? page.getByRole("button",{name:/SYNUS.*休市/})
    : page.getByRole("row").filter({hasText:"SYNUS"});
  await expect(position.locator(".mx-holding-quote-basis time")).toHaveAttribute("datetime",positionAt);
  if (process.env.TM_INSPECTION_SHOTS) {
    await page.screenshot({path:join(process.env.TM_INSPECTION_SHOTS, (isMobile ? "phone" : "desktop")+"-retained-position-times.png")});
  }
  if (isMobile) await position.tap();
  else await position.getByRole("button",{name:/查看持仓 SYNUS/}).click();
  await expect(page.getByRole("dialog").locator('time[datetime="'+positionAt+'"]').first()).toBeVisible();
});

test("an undated ISA quote shows the price and its missing time on both position surfaces", async ({page,isMobile}) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await syntheticHoldings(page);
  await page.setViewportSize(isMobile ? {width:390,height:844} : {width:1440,height:900});
  await page.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
  const stamp = day+"T21:15:00Z";
  await page.route("**/dashboard/lens/holdings-positions*", route => route.fulfill({json:{
    ...lens, brokerAsOf:stamp, positionAsOf:{B:null},
    accounts:[{...lens.accounts[0], code:"B", asOf:stamp}],
    holdings:[{...uk, account:"B", currentPrice:7}],
  }}));
  await page.goto("/holdings?account=B");
  const row = isMobile ? page.getByRole("button",{name:/SYNUK/}) : page.getByRole("row").filter({hasText:"SYNUK"});
  await expect(row.locator(".mx-holding-quote-basis")).toContainText("Time unavailable");
  if (isMobile) await row.tap();
  else await row.getByRole("button",{name:/SYNUK/}).first().click();
  const detail = page.getByRole("dialog");
  await expect(detail.locator(".mx-position-summary")).toContainText("£7.00");
  await expect(detail.locator(".mx-position-summary")).toContainText("Time unavailable");
  await detail.getByRole("button", { name: "Quote and calculation" }).click();
  await expect(detail.getByText("Time unavailable",{exact:true})).toHaveCount(2);
  if (process.env.TM_INSPECTION_SHOTS) {
    await page.screenshot({path:join(process.env.TM_INSPECTION_SHOTS,(isMobile ? "phone" : "desktop")+"-undated-isa.png")});
  }
});

test("desktop holdings use 12px cell padding", async ({ page, isMobile }) => {
  test.skip(isMobile || !process.env.PLAYWRIGHT_BASE_URL, "Requires a wide table on the preview");
  await syntheticHoldings(page);
  await page.goto("/holdings");
  const cell = page.getByRole("row").filter({ hasText: "SYNUS" }).getByRole("cell").first();
  await expect(cell).toHaveCSS("padding", "12px");
});

test("a closed listing replaces the day figure on each position surface", async ({ page }, info) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires an isolated local web build.");
  const phone = info.project.name === "mobile";
  await syntheticHoldings(page);
  await page.goto("/?range=1D");
  const overview = page.locator(".mx-overview-holdings");
  const usRow = phone ? overview.locator(".mx-ledger-item").filter({ has: page.getByRole("link", { name: /SYNUS/ }) })
    : overview.getByRole("row").filter({ hasText: "SYNUS" });
  await expect(usRow.getByText("休市", { exact: true })).toBeVisible();
  if (!phone) await expect(usRow.getByRole("cell", { name: accessible })).toBeVisible();
  const ukRow = phone ? overview.locator(".mx-ledger-item").filter({ has: page.getByRole("link", { name: /SYNUK/ }) })
    : overview.getByRole("row").filter({ hasText: "SYNUK" });
  await expect(ukRow.getByText("0.00%", { exact: true })).toBeVisible();
  expect((await new AxeBuilder({ page }).include(".mx-overview-holdings").analyze()).violations).toEqual([]);
  const evidence = process.env.TONE_QA_EVIDENCE;
  if (evidence) {
    await mkdir(evidence, { recursive: true });
    await overview.screenshot({ path: `${evidence}/closed-overview-${info.project.name}.png` });
  }
  if (!phone) {
    await usRow.locator(".mx-peek-target").hover();
    const preview = page.locator(".mx-peek").filter({ hasText: "SYNUS" });
    await expect(preview.getByText("休市", { exact: true })).toBeVisible();
    if (evidence) await preview.screenshot({ path: `${evidence}/closed-preview.png` });
  }

  await page.goto("/holdings");
  const position = phone ? page.getByRole("button", { name: new RegExp("SYNUS.*" + accessible) })
    : page.getByRole("row").filter({ hasText: "SYNUS" });
  await expect(position.getByText("休市", { exact: true })).toBeVisible();
  await expect(position.locator(".mx-holding-quote-basis")).toContainText("券商快照");
  await expect(position.locator(".mx-holding-quote-basis time")).toHaveAttribute("datetime", brokerAsOf);
  if (phone) await position.tap();
  else await position.getByRole("button", { name: /查看持仓 SYNUS/ }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByText("休市", { exact: true })).toBeVisible();
  await expect(drawer.getByText(accessible, { exact: true })).toBeAttached();
  if (evidence) await drawer.screenshot({ path: `${evidence}/closed-drawer-${info.project.name}.png` });
});

for (const locale of ["zh", "en"] as const) {
  for (const scheme of ["light", "dark"] as const) {
    test(`the holding's FX impact is consistent in ${locale} and ${scheme}`, async ({ page, isMobile }, info) => {
      test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires an isolated local web build.");
      if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
      await page.addInitScript((value) => localStorage.setItem("trading_max-locale", value), locale);
      await page.addInitScript((scheme) => localStorage.setItem("mantine-color-scheme-value", scheme), scheme);
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
      await syntheticHoldings(page);
      await page.goto("/holdings");
      await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", scheme);
      const row = isMobile ? page.getByRole("button", { name: /SYNUS/ })
        : page.getByRole("row").filter({ hasText: "SYNUS" });
      if (!isMobile) await expect(row.getByRole("cell", { name: /3\.25/ })).toBeVisible();
      const target = isMobile ? row : row.getByRole("button", { name: /SYNUS/ }).first();
      await target.focus();
      await target.press("Enter");
      const dialog = page.getByRole("dialog");
      await dialog.getByRole("button", { name: /报价与计算|Quote and calculation/ }).press("Enter");
      const fx = dialog.getByText(/^(汇率影响|FX impact)$/);
      await expect(fx).toBeVisible();
      await expect(dialog.getByText(/[-−]£3\.25/)).toBeVisible();
      const folder = process.env.HOLDINGS_QA_EVIDENCE;
      if (folder) {
        await mkdir(folder, { recursive: true });
        await page.screenshot({ path: `${folder}/holding-fx-${info.project.name}-${locale}-${scheme}.png` });
      }
    });
  }
}

test("retained ISA peek isolates same-ETF quotes across accounts and publications, and look-through restores account scope", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await page.clock.setFixedTime(new Date(brokerAsOf));
  await page.addInitScript(() => {
    localStorage.setItem("trading_max-locale", "en");
    localStorage.setItem("trading_max-time-zone", "Europe/London");
  });
  const earlierDay = "2026-11-25";
  const latestRunId = "synthetic-latest-etf";
  const retainedRunId = "synthetic-retained-etf";
  const investLatestAt = day + "T16:15:00Z";
  const isaLatestAt = day + "T16:25:00Z";
  const investRetainedAt = earlierDay + "T15:05:00Z";
  const isaRetainedAt = earlierDay + "T16:10:00Z";
  const baseEtf: Holding = {
    ...uk,
    ticker: "SYNETF",
    researchTicker: "SYNETF.L",
    name: "Synthetic Global ETF",
    isFund: true,
    fundIsin: "ZZ0000000099",
    listingMarket: "LSE",
    priceCurrency: "GBP",
    quantity: 10,
    costGbp: 1000,
    pnlGbp: 155,
    pnlPct: 0.155,
    allocationPct: 0.5,
    dayChangeClosedOn: undefined,
  };
  const latestLens = {
    runId: latestRunId,
    dataRevision: "synthetic",
    brokerAsOf,
    positionAsOf: { A: investLatestAt, B: isaLatestAt },
    totalValueGbp: 2550,
    totalInvestedGbp: 2550,
    totalCashGbp: 0,
    totalUnrealizedPnlGbp: 550,
    accounts: [
      { code: "A", isInvestable: true, totalValueGbp: 1250, investedGbp: 1250, unrealizedPnlGbp: 250, asOf: brokerAsOf },
      { code: "B", isInvestable: true, totalValueGbp: 1300, investedGbp: 1300, unrealizedPnlGbp: 300, asOf: brokerAsOf },
    ],
    holdings: [
      { ...baseEtf, account: "A", currentPrice: 125, currentValueGbp: 1250, dayChangeDate: day, dayChangeGbp: 25, dayChangePct: 0.02 },
      { ...baseEtf, account: "B", currentPrice: 130, currentValueGbp: 1300, dayChangeDate: day, dayChangeGbp: 39, dayChangePct: 0.03 },
    ],
  };
  const retainedBrokerAsOf = earlierDay + "T17:30:00Z";
  const retainedLens = {
    runId: retainedRunId,
    dataRevision: "synthetic",
    brokerAsOf: retainedBrokerAsOf,
    positionAsOf: { A: investRetainedAt, B: isaRetainedAt },
    totalValueGbp: 2255,
    totalInvestedGbp: 2255,
    totalCashGbp: 0,
    totalUnrealizedPnlGbp: 255,
    accounts: [
      { code: "A", isInvestable: true, totalValueGbp: 1100, investedGbp: 1100, unrealizedPnlGbp: 100, asOf: retainedBrokerAsOf },
      { code: "B", isInvestable: true, totalValueGbp: 1155, investedGbp: 1155, unrealizedPnlGbp: 155, asOf: retainedBrokerAsOf },
    ],
    holdings: [
      { ...baseEtf, account: "A", currentPrice: 110, currentValueGbp: 1100, dayChangeDate: earlierDay, dayChangeGbp: -11, dayChangePct: -0.01 },
      { ...baseEtf, account: "B", currentPrice: 115.5, currentValueGbp: 1155, dayChangeDate: earlierDay, dayChangeGbp: 17, dayChangePct: 0.015 },
    ],
  };
  const lookthroughUrls: URL[] = [];
  await page.route("**/api/company-logo/**", (route) => route.fulfill({ status: 204 }));
  await page.route("**/api/backend/**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/dashboard/lens/holdings-positions")) {
      return route.fulfill({ json: url.searchParams.get("runId") === retainedRunId ? retainedLens : latestLens });
    }
    if (path.endsWith("/dashboard/lens/holdings-lookthrough")) {
      lookthroughUrls.push(url);
      return route.fulfill({
        json: {
          runId: url.searchParams.get("runId") ?? latestRunId,
          lookthrough: {
            brokerAsOf: retainedBrokerAsOf,
            available: true,
            investedValueGbp: 2255,
            lookthroughCoveragePct: 1,
            gicsCoveragePct: 1,
            etfValueGbp: 2255,
            underlyingCount: 1,
            positions: [{
              entityId: "syn-underlying",
              ticker: "SYNUN",
              name: "Synthetic Underlying Co",
              country: "United States",
              valueGbp: 2255,
              allocationPct: 1,
              directValueGbp: 0,
              indirectValueGbp: 2255,
              gics: { sectorName: "Information Technology" },
              etfContributors: [{ ticker: "SYNETF", valueGbp: 2255 }],
            }],
            sources: [],
            countryAllocation: [],
            industryAllocation: [],
            gicsSubIndustryAllocation: [],
          },
        },
      });
    }
    if (path.endsWith("/research/SYNETF.L/prices")) {
      return route.fulfill({
        json: {
          ticker: "SYNETF.L",
          requestedInterval: "15m",
          actualInterval: "15m",
          asOf: brokerAsOf,
          currency: "GBP",
          timezone: "Europe/London",
          source: "Synthetic market feed",
          points: [
            { date: `${earlierDay}T16:15:00`, close: 120 },
            { date: `${day}T08:00:00`, close: 122 },
            { date: `${day}T09:00:00`, close: 126 },
          ],
          tradeMarkers: [],
          availableSessions: 2,
        },
      });
    }
    const json = path.endsWith("/health") ? { service: "trading_max-api", status: "ok", latestRunId }
      : path.endsWith("/profile") ? { accountLabels: { A: "Trading account", B: "Long-term ISA" } }
        : path.endsWith("/refresh/attention") ? { checkedAt: brokerAsOf, issues: [] }
          : path.endsWith("/research/shell") ? { status: { runId: latestRunId, overall: "fresh", artifacts: [] }, watchlistCategories: [], instruments: [] }
            : {};
    return route.fulfill({ json });
  });

  const rows = isMobile ? page.locator(".mx-mobile-holdings button") : page.getByRole("row");
  await page.goto("/holdings");
  const latestIsaRow = rows.filter({ hasText: "SYNETF" }).filter({ hasText: /Long-term ISA/ });
  await expect(latestIsaRow).toContainText("£130.00");
  if (!isMobile) {
    await latestIsaRow.locator(".mx-peek-target").hover();
    const peek = page.locator(".mx-peek:visible");
    await expect(peek).toContainText("£130.00");
    await expect(peek).toContainText("Long-term ISA");
    await expect(peek.locator(`time[datetime="${isaLatestAt}"]`)).toHaveText("Today 16:25");
    await expect(peek).not.toContainText("£125.00");
    await expect(peek).not.toContainText("£115.50");
  }

  await page.goto(`/holdings?account=B&snapshotId=${retainedRunId}&evidence=list_holdings`);
  const accountSelect = page.getByRole("combobox", { name: "Choose account" });
  await expect(accountSelect).toHaveText("Long-term ISA");
  const retainedIsaRows = rows.filter({ hasText: "SYNETF" });
  await expect(retainedIsaRows).toHaveCount(1);
  await expect(retainedIsaRows).toContainText("£115.50");
  await expect(retainedIsaRows.locator(".mx-holding-quote-basis time")).toHaveAttribute("datetime", isaRetainedAt);
  if (!isMobile) {
    await retainedIsaRows.locator(".mx-peek-target").hover();
    const peek = page.locator(".mx-peek:visible");
    await expect(peek).toContainText("£115.50");
    await expect(peek).toContainText("+1.50%");
    await expect(peek).toContainText("Long-term ISA");
    await expect(peek).toContainText("Cited snapshot");
    await expect(peek.locator(`time[datetime="${isaRetainedAt}"]`)).toHaveText("25 Nov 16:10");
    await expect(peek).not.toContainText("£110.00");
    await expect(peek).not.toContainText("£125.00");
    await expect(peek).not.toContainText("£130.00");
    await expect(peek).not.toContainText("£126.00");
    await page.keyboard.press("Escape");
  }

  await page.getByRole("tab", { name: "Look-through", exact: true }).click();
  await expect(page).toHaveURL(/account=B/);
  await expect(page).toHaveURL(/view=lookthrough/);
  await expect(page.locator(".mx-exposure-denominator")).toHaveText("of invested assets across Trading account and Long-term ISA");
  await expect(page.getByRole("button", { name: /SYNUN/ }).first()).toBeVisible();
  expect(lookthroughUrls.length).toBeGreaterThan(0);
  expect(lookthroughUrls.every((url) => !url.searchParams.has("account"))).toBe(true);
  expect(lookthroughUrls.every((url) => url.searchParams.get("runId") === retainedRunId)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);

  await page.getByRole("tab", { name: "Direct holdings", exact: true }).click();
  await expect(page).toHaveURL(/account=B/);
  await expect(page).not.toHaveURL(/view=lookthrough/);
  await expect(accountSelect).toHaveText("Long-term ISA");
  await expect(retainedIsaRows).toHaveCount(1);
  await expect(retainedIsaRows).toContainText("£115.50");
  await expect(retainedIsaRows.locator(".mx-holding-quote-basis time")).toHaveAttribute("datetime", isaRetainedAt);
});

test("holdings keep their sort direction accessible on desktop and phone", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await syntheticHoldings(page, {
    ...lens,
    holdings: [{ ...us, pnlGbp: 500_000_000_000 }, { ...uk, pnlGbp: -3 }],
  });
  await page.setViewportSize(isMobile ? { width: 390, height: 844 } : { width: 768, height: 900 });
  await page.goto("/holdings");

  if (isMobile) {
    const sort = page.getByRole("combobox", { name: "Sort holdings" });
    await sort.click();
    await page.getByRole("option", { name: "Lowest P&L" }).click();
    await expect(page).toHaveURL(/positionSort=pnl&direction=asc/);
    await expect(page.locator(".mx-mobile-holdings button").first()).toContainText("SYNUK");
    await expect(sort).toContainText("Lowest P&L");
  } else {
    const region = page.getByRole("region", { name: "Direct holdings", exact: true });
    const table = region.getByRole("table", { name: "Direct holdings" });
    const sort = table.getByRole("button", { name: "Unrealised P&L" });
    await expect(table.locator('th[aria-sort="descending"]')).toHaveText("Market value");
    await expect(region).toHaveAttribute("tabindex", "0");
    await region.focus();
    await page.keyboard.press("ArrowRight");
    await expect.poll(() => region.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0);
    await sort.press("Enter");
    await expect(sort).toBeFocused();
    await expect(table.locator('th[aria-sort="descending"]')).toHaveText("Unrealised P&L");
    await expect(table.getByRole("rowheader").first()).toContainText("SYNUS");
    await sort.press("Space");
    await expect(sort).toBeFocused();
    await expect(table.locator('th[aria-sort="ascending"]')).toHaveText("Unrealised P&L");
    await expect(table.locator("th[aria-sort]")).toHaveCount(1);
    await expect(table.getByRole("rowheader").first()).toContainText("SYNUK");
  }

  await expect(page.getByRole("status").filter({ hasText: "Sorted by Lowest P&L, 2 holdings" })).toHaveCount(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(isMobile ? 391 : 769);
});

test("Direct holdings print beyond the mounted representation's screen breakpoint", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await syntheticHoldings(page);
  await page.setViewportSize({ width: isMobile ? 390 : 1440, height: 900 });
  await page.goto("/holdings");
  const mounted = page.locator(isMobile ? ".mx-mobile-holdings.mx-holdings-active" : ".mx-desktop-holdings.mx-holdings-active");
  await expect(mounted).toContainText("SYNUK");
  await mounted.evaluate((element) => {
    const copy = element.cloneNode(true) as HTMLElement;
    copy.dataset.printProbe = "";
    document.body.append(copy);
  });
  await page.setViewportSize({ width: isMobile ? 1050 : 550, height: 850 });
  await page.emulateMedia({ media: "print" });
  await expect(page.locator("[data-print-probe]")).toHaveCSS("display", isMobile ? "flex" : "block");
});

test("WebKit landscape confines direct holdings to their own scroll region", async ({ page, isMobile }) => {
  test.skip(!isMobile || !process.env.PLAYWRIGHT_BASE_URL, "Requires a touch fixture.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await syntheticHoldings(page, { ...lens, holdings: [{ ...uk, currentValueGbp: 100_000_000_000_000 }] });
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto("/holdings");
  const region = page.getByRole("region", { name: "Direct holdings", exact: true });
  await expect(region).toBeVisible();
  expect(await region.evaluate((node) => node.scrollWidth)).toBeGreaterThan(await region.evaluate((node) => node.clientWidth));
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(845);
});

test("an absent ISA shows missing data without reporting zero or empty holdings", async ({ page }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await syntheticHoldings(page);
  await page.goto("/holdings?account=B");
  const summary = page.locator(".mx-holdings-summary");
  await expect(summary).toContainText("This snapshot has no data for this account.");
  await expect(summary).not.toContainText("£0.00");
  await expect(page.getByRole("heading", { name: "No holdings in this account" })).toHaveCount(0);
});

test("phone filters, help and fund actions fit at 320px and 200% text", async ({ page, isMobile }) => {
  test.skip(!isMobile || !process.env.PLAYWRIGHT_BASE_URL, "Requires the phone layout on a preview.");
  await page.setViewportSize({ width: 320, height: 844 });
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await syntheticHoldings(page);
  await page.goto("/holdings?positionSort=ticker&direction=desc");
  const rows = page.locator(".mx-mobile-holdings").getByRole("button");
  await expect(rows).toHaveCount(2);
  await page.addStyleTag({ content: ":root { font-size: 200% !important }" });
  await page.evaluate(() => document.fonts.ready.then(() => true));

  const search = page.getByRole("searchbox", { name: "Filter holdings" });
  await search.fill("SYNUS");
  await expect(rows).toHaveCount(1);
  await page.getByRole("button", { name: "Clear search" }).press("Enter");
  await expect(search).toBeFocused();
  await expect(rows).toHaveCount(2);
  const help = page.getByRole("button", { name: "Weight explained", exact: true });
  await help.press("Enter");
  const close = page.getByRole("button", { name: "Close explanation" });
  await expect(close).toBeInViewport({ ratio: 1 });
  await close.tap();
  await expect(help).toBeFocused();

  const fund = rows.last();
  await expect(fund).toContainText("SYNUK");
  await fund.press("Enter");
  const detail = page.getByRole("dialog", { name: "Holding detail" });
  await expect(detail.getByRole("link", { name: "View fund holdings" })).toBeVisible();
  await expect.poll(() => detail.locator(".tm-overlay-body").evaluate(el => el.scrollWidth - el.clientWidth))
    .toBeLessThanOrEqual(1);
  await detail.getByRole("button", { name: "Close holding detail" }).tap();
  await expect(fund).toBeFocused();
});

test("direct filters announce results and restore the search focus when cleared", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  const emptyIsa = {
    code: "B", name: "Stocks ISA", profile: "isa", accountType: "investable", isInvestable: true,
    asOf: brokerAsOf, navQuality: "synthetic_market_nav", totalValueGbp: 0, cashGbp: 0, investedGbp: 0,
    totalCostGbp: 0, realizedPnlGbp: 0, unrealizedPnlGbp: 0, netExternalFlowsGbp: 0, capitalDeltaGbp: 0,
    dailyReturn: null, twr: null,
  } satisfies AccountSummary;
  await syntheticHoldings(page, { ...lens, accounts: [...lens.accounts, emptyIsa] });
  await page.goto("/holdings");

  const search = page.getByRole("searchbox", { name: "Filter holdings" });
  const selector = isMobile ? ".mx-mobile-holdings" : ".mx-desktop-holdings";
  const otherSelector = isMobile ? ".mx-desktop-holdings" : ".mx-mobile-holdings";
  await expect(page.locator(selector)).toContainText("2 units");
  await expect(page.locator(otherSelector)).toHaveCount(0);
  if (isMobile) {
    const basis = page.getByRole("button", { name: "Weight explained", exact: true });
    await expect(page.locator(selector).getByRole("button", { name: /SYNUK/ })).not.toHaveAccessibleName(/including cash/);
    await basis.tap();
    const help = page.getByRole("dialog", { name: "Weight", exact: true });
    await expect(help.getByText("Share of total value across all investment accounts, including cash")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(basis).toBeFocused();
  }
  const details = page.getByRole("checkbox", { name: isMobile ? "Cost & quote" : "Cost & FX" });
  await expect(details).toBeChecked();
  await details.press("Space");
  await expect(details).not.toBeChecked();
  await expect(page.getByText("Broker snapshot ·", { exact: false })).toHaveCount(0);

  await search.fill("SYNUK");
  await expect(page.getByRole("status").filter({ hasText: "1 / 2 holdings" })).toHaveCount(1);
  const count = page.locator(".mx-holdings-list .mx-metric-note");
  await expect(count).toHaveText("1 / 2");
  await expect(count).toHaveCSS("font-size", "12px");
  await expect(count).toHaveCSS("margin-top", isMobile ? "4px" : "6px");
  await expect(count).toHaveCSS("font-weight", isMobile ? "500" : "400");
  expect(await count.evaluate((element) => {
    const sample = document.createElement("span");
    sample.style.color = "var(--mx-muted)";
    element.append(sample);
    const matches = getComputedStyle(element).color === getComputedStyle(sample).color;
    sample.remove();
    return matches;
  })).toBe(true);
  await page.getByRole("button", { name: "Clear search" }).press("Enter");
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("");
  await expect(page.getByRole("status").filter({ hasText: "2 / 2 holdings" })).toHaveCount(1);

  await search.fill("no such holding");
  await expect(page.getByRole("status").filter({ hasText: "No matching holdings" })).toHaveCount(1);
  await page.getByRole("button", { name: "Clear filters" }).press("Space");
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("");

  const invested = page.locator(".mx-holdings-summary .mx-metric").filter({ hasText: "Invested value" }).locator(".mx-number-value");
  await expect(invested).toHaveText("£80.00");
  await page.getByRole("combobox", { name: "Choose account" }).click();
  await page.getByRole("option", { name: "Stocks ISA" }).click();
  await expect(invested).toHaveText("£0.00");
  await expect(invested).toHaveCSS("animation-name", "mx-fade");
  await expect(invested).toHaveCSS("animation-duration", "0.16s");
  await expect(page.getByRole("heading", { name: "No holdings in this account" })).toBeVisible();
});

test("the earnings date exposes its research snapshot from a holding detail", async ({ page }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local fixture.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await syntheticHoldings(page);
  const generatedAt = "2026-11-25T15:10:00Z";
  await page.route("**/api/backend/research/SYNUS/lens/overview?**", (route) => route.fulfill({
    json: { ticker: "SYNUS", generatedAt, nextEarningsDate: "2026-12-02" },
  }));
  await page.goto("/holdings");
  await page.getByRole("button", { name: /SYNUS/ }).press("Enter");
  const holding = page.getByRole("dialog", { name: "Holding detail" });
  const earnings = holding.getByRole("button", { name: "Next earnings · 2 Dec" });
  await expect(earnings).toBeVisible();
  await earnings.press("Space");
  const evidence = page.getByRole("dialog", { name: "Next earnings" });
  await expect(evidence).toContainText("Research snapshot");
  await expect(evidence.locator(`time[datetime="${generatedAt}"]`)).toHaveText("25 Nov 15:10");
  await page.keyboard.press("Escape");
  await expect(earnings).toBeFocused();
  await expect(holding).toBeVisible();
});
