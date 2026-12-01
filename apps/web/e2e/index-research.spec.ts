import { expect, test, webkit, type Page } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import { formatCalendarDate } from "../ui/formatters";
import { tapRecordsBottom } from "./chart-records";
import type { components } from "../lib/api-schema";
import type { IndexConstituent } from "../workspace/market-indices-data";

const index = {
  id: "synthetic-index", name: "Synthetic broad market", nameZh: "合成宽基指数", scope: "us",
  currency: "USD", compiler: "Synthetic compiler", compilerId: "SYN-PR", seriesCode: "SYN-PR",
  variant: "PR", hedging: "unhedged", kind: "index", basis: "price", aliases: ["SYNX"], symbol: "^SYN",
  familyId: "synthetic-index", ranges: ["1D", "3M", "1Y", "MAX"], calendar: "XNYS", rights: "provider-terms",
};
const alternative = { ...index, id: "synthetic-second", name: "Synthetic second", nameZh: "合成对照指数" };
const privateValue = 71;
const stamp = "2026-10-06T20:00:00Z";
const members = [
  { ticker: "SYN1", name: "Synthetic A", isin: "ZZ0000000001", weight: .65, move: .02, contribution: .013, country: "Synthetic country" },
  { ticker: "SYN2", name: "Synthetic B", isin: "ZZ0000000002", weight: .25, move: -.019, contribution: -.00475, country: "Synthetic country" },
  { ticker: "SYN3", name: "Synthetic C", isin: "ZZ0000000003", weight: .10, move: null, contribution: null, country: "Synthetic country" },
];
const composition = {
  source: "Synthetic issuer", sourceUrl: "https://issuer.example", holdingsDate: "2026-10-05", sessionDate: "2026-10-06",
  basketBasis: "issuer-portfolio", coverage: .9, weighting: "cap", members, up: 1, flat: 0, down: 1, uncovered: 1,
  highs52w: 1, lows52w: 0, eligible52w: 2, equalWeightMove: .0005, capWeightMove: .00825, totalMove: .009,
  waterfall: [
    { key: "SYN1", contribution: .013 }, { key: "SYN2", contribution: -.00475 },
    { key: "rest", contribution: 0 }, { key: "residual", contribution: .00075 },
  ],
};
const product = {
  isin: "ZZ0000000100", ticker: "SYNF.L", name: "Synthetic tracker", shareCurrency: "USD", domicile: "IE", hedged: false,
  benchmarkId: index.id, group: "held", relationship: "exact", evidenceUrl: "https://issuer.example",
  expenseRatio: 0.002, evidenceDate: "2026-10-06", valueGbp: privateValue,
};
const points = Array.from({ length: 48 }, (_, n) => ({
  at: new Date(Date.UTC(2026, 7, 3 + n)).toISOString(), value: 550 + 2 * n + 8 * Math.sin(n),
}));
const fundIsin = "ZZ0000000100";
const shell = {
  status: { runId: "synthetic-index", freshness: "fresh" }, watchlistCategories: [],
  instruments: [{ ticker: "SYNF.L", name: "Synthetic tracker", exchange: "LSE", held: true, isFund: true, watchlisted: true, status: "ready" }],
};

const publishedSeriesId = "f".repeat(20);
type FundOverrides = Partial<Pick<components["schemas"]["FundResearch"], "benchmarkRelationship" | "oneYearTracking" | "dailyTracking">>;
async function indexFixture(
  page: Page, baseURL: string, locale: "zh" | "en" = "zh", unconfirmedTracking = false,
  constituentRows: IndexConstituent[] = members, fundOverrides: FundOverrides = {},
) {
  const origin = new URL(baseURL).origin;
  await page.clock.install({ time: new Date(stamp) });
  await page.addInitScript((value) => localStorage.setItem("trading_max-locale", value), locale);
  await page.route("**/*", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== origin || req.method() !== "GET") return route.abort();
    if (url.pathname.startsWith("/api/company-logo/")) return route.fulfill({ status: 204 });
    if (!url.pathname.startsWith("/api/backend/")) return route.continue();
    const path = url.pathname.replace(/^\/api\/backend/, "");
    if (path === "/indices/catalog") return route.fulfill({ json: [index, alternative] });
    if (path === "/research/shell") return route.fulfill({ json: shell });
    if (path.includes("/lens/")) return route.fulfill({ json: {
      ticker: "SYNF.L", view: "fundamentals", runId: "synthetic-index", generatedAt: stamp,
      context: { assetType: "ETF", quote: { price: 12, currency: "GBP" }, datasets: [], capabilities: [] },
    } });
    if (path.endsWith("/fund")) return route.fulfill({ json: {
      ticker: "SYNF.L", state: "available", fetchedAt: stamp, isin: fundIsin, benchmark: index, indexName: index.nameZh,
      dailyTracking: {
        isin: fundIsin, benchmarkId: index.id, state: unconfirmedTracking ? "hedged-comparison-unconfirmed" : "available",
        navCurrency: "USD", benchmarkCurrency: "USD",
        sourceUrl: product.evidenceUrl, summary: {
          firstDate: "2026-01-01", lastDate: "2026-10-01", commonObservations: 192, dailyReturnObservations: 190,
          trackingDifference: -.001, trackingError: .005,
        },
        points: points.map(({ at, value }, i) => ({
          date: at.slice(0, 10), nav: value / 20, benchmarkLevel: value,
          cumulativeDifference: -i / 10000, rollingTrackingError: i / 10000,
        })),
      },
      ...fundOverrides,
    } });
    if (path.endsWith("/research")) return route.fulfill({ json: {
      index, depth: "L2", quote: { level: 612, change: .009, asOf: stamp, state: "closed" },
      technical: { ticker: index.id, score: 68, asOf: stamp, state: "偏强", scoreExplanationState: "unavailable" },
      exposure: { totalGbp: privateValue, directGbp: 21, lookThroughGbp: 50, matchedIsins: 2, asOf: stamp },
      composition: { ...composition, members: constituentRows },
      products: [
        product, { ...product, isin: "ZZ0000000101", ticker: "SYN2", valueGbp: null,
          group: "similar", relationship: "similar-exposure" },
      ],
    } });
    if (path.endsWith("/history")) return route.fulfill({ json: {
      index, range: url.searchParams.get("range"), state: "available", sourceInterval: "1d", displayInterval: "1d", publishedSeriesId,
      points: path.includes("second") ? points.map(({ at, value }) => ({ at, value: value + 20 })) : points,
      gaps: [],
    } });
    if (path === "/securities/search") return route.fulfill({ json: { source: "registry", query: "SYNX", results: [] } });
    return route.fulfill({ json: {} });
  });
}

async function exercise(page: Page, baseURL: string, name: string) {
  await indexFixture(page, baseURL);
  await page.goto(new URL("/research?ticker=SYNF.L&view=tracking", baseURL).href);
  await expect(page.getByRole("region", { name: "累计跟踪差" })).toBeVisible();
  const trackingError = page.getByRole("region", { name: "滚动一年跟踪误差" });
  await expect(trackingError).toBeVisible();
  if (name === "mobile") await expect(trackingError).toHaveCSS("border-top-width", "1px");
  const exactValues = trackingError.getByRole("button", { name: "查看精确读数" });
  await expect(exactValues).toHaveCSS("position", "absolute");
  const closedHeight = (await trackingError.boundingBox())!.height;
  await exactValues.press("Space");
  await expect(trackingError.getByRole("table")).toBeVisible();
  await exactValues.press("Enter");
  await expect(trackingError.getByRole("table")).toBeHidden();
  await expect.poll(async () => (await trackingError.boundingBox())!.height).toBe(closedHeight);
  await page.getByRole("link", { name: index.nameZh }).click();
  await expect(page).toHaveURL(/type=index&index=synthetic-index$/);
  await expect(page.getByRole("heading", { name: index.nameZh })).toBeVisible();
  // Coverage depth is internal: the page shows what it has, not an L-grade.
  await expect(page.getByText("L2", { exact: true })).toHaveCount(0);
  await expect(page.getByText("已匹配敞口")).toBeVisible();
  // The holding's value never reaches the address; the port is the server's, not the page's.
  const address = new URL(page.url());
  expect(address.pathname + address.search).not.toContain(String(privateValue));
  // An index joins the research list the way a stock or fund does, and is listed there.
  await page.getByRole("button", { name: "加入研究清单", exact: true }).click();
  await expect(page.getByRole("button", { name: "加入研究清单", exact: true })).toHaveCount(0);
  const listTrigger = page.getByRole("button", { name: index.nameZh + "，打开研究清单" });
  const list = page.getByRole("dialog", { name: "研究清单" });
  await listTrigger.click();
  await expect(list.getByRole("link", { name: new RegExp(index.nameZh) })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(list).toBeHidden();
  await expect(listTrigger).toBeFocused();
  await page.getByRole("button", { name: "更多操作" }).click();
  await expect(page.getByRole("menuitem", { name: "从研究清单移除" })).toBeEnabled();
  await page.keyboard.press("Escape");
  const tabs = page.getByRole("tablist", { name: "研究视角" });
  await tabs.getByRole("tab", { name: "跟踪产品" }).click();
  await expect(page.getByRole("region", { name: "我持有" })).toContainText("SYNF.L");
  await expect(page.getByRole("region", { name: "相似敞口" })).toContainText("SYN2");

  const screenshotDir = process.env.TRADING_MAX_INDEX_SCREENSHOTS;
  if (screenshotDir) await mkdir(screenshotDir, { recursive: true });
  await tabs.getByRole("tab", { name: "成分与权重" }).click();
  const heatmap = page.getByRole("figure", { name: "成分热图" });
  await expect(heatmap).toBeVisible();
  // Missing quotes stay distinct from priced moves, carry no pointer-only title, and inspect by tap/keys.
  await expect(heatmap.locator('button[data-tone="up"]')).toHaveCount(1);
  await expect(heatmap.locator('button[data-tone="down"]')).toHaveCount(1);
  await expect(heatmap.locator('button[data-tone="missing"]')).toHaveCount(1);
  await expect(heatmap.locator("button[title]")).toHaveCount(0);
  if (name !== "mobile") {
    // Landscape panel keeps the 100x100 normalised split: the 65% constituent spans full width on top.
    const boxHost = (await heatmap.locator(".mx-index-research-heatmap").boundingBox())!;
    const box1 = (await heatmap.locator('button[data-key="ZZ0000000001"]').boundingBox())!;
    const box2 = (await heatmap.locator('button[data-key="ZZ0000000002"]').boundingBox())!;
    const box3 = (await heatmap.locator('button[data-key="ZZ0000000003"]').boundingBox())!;
    expect(box1.width).toBeGreaterThanOrEqual(boxHost.width - 2);
    expect(box2.y).toBeGreaterThanOrEqual(box1.y + box1.height);
    expect(Math.abs(box2.y - box3.y)).toBeLessThanOrEqual(1);
  }
  const tileRadius = await heatmap.locator("button").first().evaluate((el) => getComputedStyle(el).borderTopLeftRadius);
  expect(tileRadius).toBe("12px");
  const firstTile = heatmap.locator("button").first();
  await firstTile.click();
  await expect(heatmap.locator("figcaption")).toContainText("SYN1");
  await firstTile.focus();
  await page.keyboard.press("ArrowDown");
  await expect(heatmap.locator("figcaption")).toContainText(/SYN2|SYN3/);
  await expect(page.getByRole("list", { name: "贡献瀑布" })).toContainText("对账残差");
  await expect(page.getByText("指数涨跌", { exact: true })).toBeVisible();
  if (screenshotDir) await page.screenshot({ path: `${screenshotDir}/index-members-${name}-light.png`, animations: "disabled", scale: "css" });

  await tabs.getByRole("tab", { name: "价格与走势" }).click();
  await expect(page.getByRole("region", { name: "回撤" })).toBeVisible();
  await page.getByRole("combobox", { name: "比较指数" }).fill(alternative.nameZh);
  await page.getByRole("option", { name: alternative.nameZh }).click();
  await expect(page.getByText("基准化 · 100")).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("switch", { name: "对数" }).focus();
  await page.getByRole("switch", { name: "对数" }).press("Space");
  await expect(page.getByRole("switch", { name: "对数" })).toBeChecked();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  if (screenshotDir) {
    await page.emulateMedia({ colorScheme: "dark" });
    await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", "dark");
    await page.screenshot({ path: `${screenshotDir}/index-price-${name}-dark.png`, animations: "disabled", scale: "css" });
  }
}

test("a fund benchmark opens an index with private exposure, constituents and chart tools", async ({ page, baseURL }, info) => {
  await page.setViewportSize({ width: info.project.name === "mobile" ? 390 : 1440, height: 900 });
  await exercise(page, baseURL!, info.project.name);
});

test("an exiting Research list leaves focus with immediately opened actions", async ({ page, baseURL, isMobile }) => {
  await indexFixture(page, baseURL!, "en");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.goto(`/research?type=index&index=${index.id}`);
  await page.getByRole("button", { name: "Add to research list", exact: true }).click();
  const actions = page.getByRole("button", { name: "More actions", exact: true });
  await expect(actions).toBeVisible();
  const box = (await actions.boundingBox())!;
  const activatedDuringExit = await actions.evaluateHandle(button => {
    let duringExit = false;
    button.addEventListener("pointerdown", () => {
      duringExit = Boolean(document.querySelector('[data-slot="sheet-content"][data-ending-style]'));
    }, { once: true });
    return () => duringExit;
  });
  const listTrigger = page.getByRole("button", { name: index.name + ", open research list" });
  const list = page.getByRole("dialog", { name: "Research list", exact: true });
  await listTrigger.click();
  await expect(list).toHaveCSS("opacity", "1");
  const exit = await list.evaluateHandle(sheet => {
    let animations: Animation[] = [];
    const observer = new MutationObserver(() => {
      if (!sheet.hasAttribute("data-ending-style")) return;
      observer.disconnect();
      // Keep the sheet in its real exit state while the driver sends pointer input.
      animations = sheet.getAnimations();
      animations.forEach(animation => animation.pause());
    });
    observer.observe(sheet, { attributes: true, attributeFilter: ["data-ending-style"] });
    return {
      paused: () => animations.length > 0 && animations.every(animation => animation.playState === "paused"),
      resume: () => {
        observer.disconnect();
        animations.forEach(animation => animation.play());
      },
    };
  });
  try {
    await page.keyboard.press("Escape");
    await expect.poll(() => exit.evaluate(control => control.paused())).toBe(true);
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    if (isMobile) await page.touchscreen.tap(x, y);
    else await page.mouse.click(x, y);
    expect(await activatedDuringExit.evaluate(read => read())).toBe(true);
  } finally {
    await exit.evaluate(control => control.resume());
    await exit.dispose();
    await activatedDuringExit.dispose();
  }
  const menu = page.getByRole("menu");
  await expect(menu).toBeVisible();
  await expect(page.locator('[data-slot="sheet-content"]')).toHaveCount(0);
  await expect(listTrigger).not.toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(menu.getByRole("menuitem", { name: "Remove from research list" })).toBeFocused();
});

test("index overview keeps the full-size technical score on phones", async ({ page, baseURL }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await indexFixture(page, baseURL!, "en");
  await page.goto(`/research?type=index&index=${index.id}`);
  const score = page.locator(".mx-tech-number strong");
  await expect(score).toHaveText("68");
  await expect(score).toHaveCSS("font-size", "64px");
  await page.addStyleTag({ content: "html { font-size: 125% !important; }" });
  await expect(score).toHaveCSS("font-size", "80px");
});

test("index recovery distinguishes an empty choice from a failed lookup and returns focus", async ({ page, baseURL }) => {
  await indexFixture(page, baseURL!, "en");
  const recovery = page.getByRole("button", { name: "Research list", exact: true });
  const list = page.getByRole("dialog", { name: "Research list" });
  await page.goto("/research?type=index");
  await expect(page.getByRole("heading", { level: 2, name: "Choose an index" })).toBeVisible();
  await recovery.press("Enter");
  await expect(list.getByRole("link", { name: /Synthetic broad market/ })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(recovery).toBeFocused();
  await page.goto("/research?type=index&index=unknown");
  await expect(page.getByRole("heading", { level: 2, name: "Index not found" })).toBeVisible();
  await recovery.press("Enter");
  await list.getByRole("link", { name: /Synthetic broad market/ }).click();
  await expect(list).toBeHidden();
  const first = page.getByRole("button", { name: "Synthetic broad market, open research list" });
  await expect(first).toBeFocused();
  await first.press("Enter");
  await list.getByRole("link", { name: /Synthetic second/ }).click();
  await expect(list).toBeHidden();
  await expect(page.getByRole("button", { name: "Synthetic second, open research list" })).toBeFocused();
});

test("phone taps at the bottom of research chart disclosures open the exact records", async ({ page, baseURL, isMobile }) => {
  test.skip(!isMobile, "Requires a touch context.");
  await page.setViewportSize({ width: 390, height: 844 });
  await indexFixture(page, baseURL!, "en");
  await page.goto("/research?ticker=SYNF.L&view=tracking");
  for (const title of ["Cumulative tracking difference", "Rolling one-year tracking error"]) {
    const chart = page.getByRole("region", { name: title, exact: true });
    await expect(chart.locator("[data-tm-chart-ready]")).toBeVisible();
    const trigger = chart.getByRole("button", { name: "View exact values" });
    const closedHeight = (await chart.boundingBox())!.height;
    await tapRecordsBottom(trigger);
    await expect(chart.getByRole("table")).toBeVisible();
    await trigger.press("Enter");
    await expect.poll(async () => (await chart.boundingBox())!.height).toBe(closedHeight);
  }

  await page.getByRole("link", { name: index.nameZh }).click();
  await page.getByRole("tab", { name: "Price & trend" }).click();
  const price = page.locator("section.mx-panel").filter({ has: page.getByRole("heading", { name: "Price & trend", exact: true }) });
  const trigger = price.getByRole("button", { name: "View exact values" }).first();
  await tapRecordsBottom(trigger);
  await expect(price.getByRole("table")).toBeVisible();
  await trigger.press("Enter");
  for (const title of ["Drawdown", "Rolling volatility · 20 bars"]) {
    const chart = price.getByRole("region", { name: title, exact: true });
    await expect(chart.locator("[data-tm-chart-ready]")).toBeVisible();
    await tapRecordsBottom(chart.getByRole("button", { name: "View exact values" }));
    await expect(chart.getByRole("table")).toBeVisible();
  }
});

test("phone taps at the bottom of unconfirmed tracking chart disclosures open the exact records", async ({ page, baseURL, isMobile }) => {
  test.skip(!isMobile, "Requires a touch context.");
  await page.setViewportSize({ width: 390, height: 844 });
  await indexFixture(page, baseURL!, "en", true);
  await page.goto("/research?ticker=SYNF.L&view=tracking");
  for (const title of ["Share-class NAV · USD", "Benchmark index · USD"]) {
    const chart = page.getByRole("region", { name: title, exact: true });
    await expect(chart.locator("[data-tm-chart-ready]")).toBeVisible();
    await tapRecordsBottom(chart.getByRole("button", { name: "View exact values" }));
    await expect(chart.getByRole("table")).toBeVisible();
  }
});

const exactFundBenchmark = {
  benchmarkId: index.id, domicile: "IE", evidenceDate: "2026-10-06", evidenceUrl: product.evidenceUrl,
  hedged: false, isin: fundIsin, relation: "exact", shareCurrency: "GBP", ticker: "SYNF.L",
} as const;

test("tracking discloses an annual currency mismatch with an exact benchmark", async ({ page, baseURL, isMobile }) => {
  await indexFixture(page, baseURL!, "en", false, members, {
    benchmarkRelationship: exactFundBenchmark,
    oneYearTracking: { state: "incomparable", currency: "GBP", benchmarkCurrency: "USD" },
  });
  await page.goto("/research?ticker=SYNF.L&view=tracking");
  await expect.soft(page.getByText("Different currencies", { exact: true })).toBeVisible();
  const reading = page.getByRole("button", { name: "1-year tracking difference · Incomparable" });
  if (isMobile) await reading.tap();
  else await reading.click();
  await expect(page.getByRole("dialog", { name: "1-year tracking difference" })).toContainText("Period end unavailable");
});

test("tracking shows only daily series with observations", async ({ page, baseURL }) => {
  await indexFixture(page, baseURL!, "en", true, members, {
    dailyTracking: {
      isin: fundIsin, benchmarkId: index.id, state: "hedged-comparison-unconfirmed",
      navCurrency: "GBP", benchmarkCurrency: "USD", benchmarkUnit: "index-points",
      sourceUrl: product.evidenceUrl, returnBasis: "net-total-return",
      points: [{ date: "2026-10-06", nav: 100 }],
    },
  });
  await page.goto("/research?ticker=SYNF.L&view=tracking");
  await expect(page.getByRole("region", { name: "Share-class NAV · GBP", exact: true })).toBeVisible();
  await expect.soft(page.getByRole("region", { name: "Benchmark index · USD", exact: true })).toHaveCount(0);
  await expect(page.getByText("The share-class NAV and index are shown separately.", { exact: true })).toHaveCount(0);
});

test("tracking names the family and unknown basis when the index catalogue fails", async ({ page, baseURL }) => {
  await indexFixture(page, baseURL!, "en", true, members, {
    benchmarkRelationship: { ...exactFundBenchmark, relation: "unconfirmed", comparisonId: alternative.id },
  });
  await page.route("**/api/backend/indices/catalog", route => route.fulfill({ status: 503, json: { detail: "Synthetic outage" } }));
  await page.goto("/research?ticker=SYNF.L&view=tracking");
  await expect(page.getByRole("link", { name: "synthetic-second · Basis unavailable" })).toHaveAttribute("href", "/research?type=index&index=synthetic-second");
});

test("index reading questions keep the selected series and typed chat uses page context", async ({ page, baseURL, isMobile }) => {
  await indexFixture(page, baseURL!);
  await page.route("**/api/backend/profile",route => route.fulfill({json:{accountLabels:{},assistantEnabled:true}}));
  const date = points[10].at.slice(0, 10);
  const reads: string[] = [];
  const readingContext = {index_id:index.id, ticker:index.symbol, published_series_id:publishedSeriesId};
  await page.route("**/api/backend/assistant/**", route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/status")) return route.fulfill({ json: { ready: true } });
    if (url.pathname.includes("/key-moments/")) {
      const q = url.searchParams;
      expect(q.get("index_id")).toBe(index.id);
      expect(q.get("published_series_id")).toBe(publishedSeriesId);
      return route.fulfill({ json: { data: { published_series_id: publishedSeriesId, start:q.get("start"), end:q.get("end"), items:[{date}] } } });
    }
    if (url.pathname.endsWith("/chat")) return route.fulfill({status:429, json:{detail:{code:"provider_rate_limited"}}});
    if (!url.pathname.endsWith("/reading")) return route.fulfill({ json: {} });
    const role = url.pathname.split("/").at(-2)!;
    const body = route.request().postDataJSON();
    expect(body).toMatchObject({ snapshotId:shell.status.runId, context:readingContext });
    if (role === "key-moment") expect(body.context.date).toBe(date);
    reads.push(role);
    const evidence = {source:"market", tool:"research_position", evidenceId:"ev_index", arguments:{index:index.id}};
    const reading = {role, version:shell.status.runId, snapshotId:shell.status.runId, asOf:stamp,
      lines: [{zh:"指数点位", en:"Index level", evidence}, {zh:"同期变动", en:"Period change", evidence}]};
    return route.fulfill({contentType:"application/x-ndjson",body:JSON.stringify({type:"result", reading})+"\n"});
  });
  const path = "/research?type=index&index=" + index.id;
  await page.goto(path);
  await expect(page.locator(".mx-index-research-chart-top")).toBeVisible();
  await page.locator("[data-assistant-trigger]").click();
  const opening = page.locator(".mx-assistant-opening");
  await expect(opening.getByRole("heading")).toContainText(index.nameZh);
  await expect(opening.locator(".mx-reading-line")).toHaveCount(2);
  expect(reads).toEqual(["your-position"]);
  const ask = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await opening.locator(".mx-assistant-questions button").first().click();
  expect((await ask).postDataJSON().context).toMatchObject({
    page:"research", role:"your-position", ticker:index.symbol, indexId:index.id, lens:"overview",
    scope:"broker_total", snapshotId:shell.status.runId, object:readingContext,
  });
  await expect(page.getByRole("button", {name:"重试", exact:true})).toBeVisible();
  await expect(page.locator(".mx-assistant-scope")).toHaveText("研究");
  const composer = page.getByRole("textbox", {name:"消息"});
  await composer.fill("How has the market changed?");
  const typed = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await typed).postDataJSON().context).toEqual({page:"research", timezone:expect.any(String)});
  await page.goto(path + "&view=price");
  const track = page.locator(".mx-track-moment");
  await expect(track.locator("time")).toHaveAttribute("datetime", date);
  expect(reads).toEqual(["your-position"]);
  await track.click();
  const card = page.locator(isMobile ? ".mx-reading-sheet" : ".mx-anchored-reading");
  await expect(card.locator(".mx-reading-line")).toHaveCount(2);
  if (isMobile) await page.keyboard.press((await page.locator("[data-assistant-trigger]").getAttribute("aria-keyshortcuts")) === "Meta+J" ? "Meta+j" : "Control+j");
  else await page.locator("[data-assistant-trigger]").click();
  await expect(opening.getByRole("heading")).toContainText(index.nameZh + " · " + formatCalendarDate(date, "zh", new Date(stamp)));
  await expect(opening.locator(".mx-reading-line")).toHaveText([/指数点位/, /同期变动/]);
  await expect(opening.getByRole("button", {name:/当天有哪些已核实的事件/})).toBeEnabled();
  expect(reads).toEqual(["your-position", "key-moment"]);
  await expect(page.locator(".mx-earnings-brief")).toHaveCount(0);
});

test("the index research lenses fit WebKit at the app width", async ({ baseURL }, info) => {
  test.skip(info.project.name !== "desktop", "Run the app viewport once");
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1100, height: 850 } });
    await exercise(page, baseURL!, "webkit-1100");
  } finally {
    await browser.close();
  }
});

for (const [locale, expected] of [
  ["zh", ["其余已覆盖成分", "对账残差"]],
  ["en", ["Other covered constituents", "Reconciliation residual"]],
] as const) {
  test(`constituent heatmap excludes sub-pixel tiles from focus, wraps phone waterfall labels and respects 20px root (${locale})`, async ({ page, baseURL }, info) => {
    test.skip(locale === "en" && info.project.name !== "mobile", "Phone bilingual waterfall check");
    await indexFixture(page, baseURL!, locale);
    const subpixelMembers = [
      { ticker: "SYN1", name: "Synthetic A", isin: "ZZ0000000001", weight: 0.65, move: 0.02, contribution: 0.013, country: "Synthetic country" },
      { ticker: "SYN2", name: "Synthetic B", isin: "ZZ0000000002", weight: 0.25, move: -0.019, contribution: -0.00475, country: "Synthetic country" },
      { ticker: "SYN3", name: "Synthetic C", isin: "ZZ0000000003", weight: 0.0999, move: null, contribution: null, country: "Synthetic country" },
      { ticker: "TINY", name: "Synthetic Tiny", isin: "ZZ0000000004", weight: 0.0001, move: 0.01, contribution: 0.000001, country: "Synthetic country" },
    ];
    await page.route("**/api/backend/indices/*/research**", (route) => route.fulfill({ json: {
      index, depth: "L2", quote: { level: 612, change: 0.009, asOf: stamp, state: "closed" },
      composition: { ...composition, members: subpixelMembers },
      products: [],
    } }));
    await page.addInitScript(() => {
      const apply = () => {
        if (!document.documentElement) return false;
        document.documentElement.style.fontSize = "125%";
        return true;
      };
      if (!apply()) {
        new MutationObserver((_, observer) => {
          if (apply()) observer.disconnect();
        }).observe(document, { childList: true });
      }
    });
    await page.setViewportSize({ width: info.project.name === "mobile" ? 390 : 1280, height: 900 });
    await page.goto("/research?type=index&index=synthetic-index&view=constituents");

    const heatmap = page.getByRole("figure", { name: locale === "zh" ? "成分热图" : "Constituent heatmap" });
    expect(await heatmap.evaluate((el) => getComputedStyle(el).marginLeft === "0px" && getComputedStyle(el).marginRight === "0px")).toBe(true);
    await expect(heatmap.locator("button")).toHaveCount(3);
    await expect(heatmap.locator('button[data-key="ZZ0000000004"]')).toHaveCount(0);
    await expect(page.getByRole("link", { name: /TINY/ })).toBeVisible();

    // At 20px root font, labelled tiles must not clip vertically or horizontally.
    const clipped = await heatmap.locator('button[data-label-tier]:not([data-label-tier="none"])').evaluateAll((buttons) =>
      buttons.filter((button) => {
        const btnStyle = getComputedStyle(button);
        const btnRect = button.getBoundingClientRect();
        const innerBottom = btnRect.bottom - (parseFloat(btnStyle.paddingBottom) || 0) + 0.5;
        const innerRight = btnRect.right - (parseFloat(btnStyle.paddingRight) || 0) + 0.5;
        return [...button.querySelectorAll("strong, span")].some((child) => {
          const rect = child.getBoundingClientRect();
          return child.scrollWidth > child.clientWidth + 1 || rect.bottom > innerBottom || rect.right > innerRight;
        });
      }).length);
    expect(clipped).toBe(0);

    if (info.project.name === "mobile") {
      const waterfall = page.getByRole("list", { name: locale === "zh" ? "贡献瀑布" : "Contribution waterfall" });
      await expect(waterfall).toBeVisible();
      for (const text of expected) {
        const label = waterfall.getByText(text, { exact: true });
        await expect(label).toBeVisible();
        const metrics = await label.evaluate((el) => {
          const cs = getComputedStyle(el);
          return {
            overflows: el.scrollWidth > el.clientWidth + 1,
            textOverflow: cs.textOverflow,
            whiteSpace: cs.whiteSpace,
          };
        });
        expect(metrics.overflows).toBe(false);
        expect(metrics.textOverflow).not.toBe("ellipsis");
        expect(metrics.whiteSpace).not.toBe("nowrap");
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    }
  });
}


test("constituent sorting returns to page one and keeps instrument identity", async ({ page, baseURL, isMobile }) => {
  const manyMembers = Array.from({ length: 24 }, (_, index) => ({
    ...members[0],
    ticker: `SYN${String(index).padStart(2, "0")}`,
    isin: `ZZ${String(index).padStart(10, "0")}`,
    weight: (24 - index) / 300,
    move: index * 0.001,
  }));
  await indexFixture(page, baseURL!, "en", false, manyMembers);
  await page.goto("/research?type=index&index=synthetic-index&view=constituents");
  const region = page.getByRole("region", { name: "Constituent weights", exact: true });
  const sort = page.getByRole("combobox", { name: "Sort constituents" });
  await expect(region.getByRole("link").first()).toContainText("SYN00");
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(region.getByRole("link").first()).toContainText("SYN20");
  // SYN20 appears on both sides of the page reset. React must retain that node.
  const retained = await region.getByRole("link", { name: /SYN20/ }).elementHandle();
  await sort.click();
  await page.getByRole("option", { name: "By move" }).click();
  await expect(sort).toBeFocused();
  await expect(region.getByRole("link").first()).toContainText("SYN23");
  expect(await region.getByRole("link", { name: /SYN20/ }).evaluate((node, original) => node === original, retained)).toBe(true);
  await expect(page.getByRole("status").filter({ hasText: "Sorted by move, 24 constituents" })).toHaveCount(1);
  if (isMobile) {
    await expect(region.getByRole("table")).toHaveCount(0);
    await expect(region.getByText("Weight", { exact: true }).first()).toBeVisible();
    await expect(region.getByText("Move", { exact: true }).first()).toBeVisible();
  } else {
    await expect(region.locator('th[aria-sort="descending"]')).toHaveText("Move");
  }
});
