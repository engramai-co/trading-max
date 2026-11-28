import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";

const technical = "/research?ticker=NVDA&view=technical";

test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");

for (const locale of ["en", "zh"] as const) {
  test(`the short phone chart keeps every compact range available before the plot in ${locale}`, async ({ page, isMobile }) => {
    test.skip(!isMobile, "Short touch viewport.");
    await page.addInitScript((language) => localStorage.setItem("trading_max-locale", language), locale);
    await page.setViewportSize({ width: 375, height: 667 });
    await page.goto(technical);

    const panel = page.locator(".mx-tech-chart");
    const chart = panel.locator("[data-tm-chart-ready]");
    const full = panel.getByRole("button", { name: locale === "en" ? "Full chart" : "完整图表" });
    const title = panel.getByRole("heading", { name: /Price history|价格走势/ });
    await expect(chart).toBeVisible();
    const controls = panel.locator(".mx-price-common");
    expect(await controls.evaluate((row) => {
      const plot = row.closest(".mx-tech-chart")?.querySelector(".mx-plot");
      return !!plot && !!(row.compareDocumentPosition(plot) & Node.DOCUMENT_POSITION_FOLLOWING);
    })).toBe(true);
    const [controlsBox, chartBox] = await Promise.all([controls.boundingBox(), chart.boundingBox()]);
    expect(controlsBox!.y + controlsBox!.height).toBeLessThanOrEqual(chartBox!.y + 1);
    const [titleBox, fullBox] = await Promise.all([title.boundingBox(), full.boundingBox()]);
    expect(fullBox!.y).toBeLessThan(titleBox!.y + titleBox!.height);
    const dock = page.locator(".mx-mobile-dock");
    await expect(dock).toBeVisible();
    const dockEdge = (await dock.boundingBox())!.y;
    await expect.poll(() => chart.locator("canvas").first().evaluate((canvas: HTMLCanvasElement) => {
      const box = canvas.getBoundingClientRect();
      const rgba = canvas.getContext("2d")!.getImageData(0, 0, canvas.width, canvas.height).data;
      for (let i = 0; i < rgba.length; i += 4) {
        const red = rgba[i], green = rgba[i + 1], blue = rgba[i + 2];
        if (rgba[i + 3] > 200 && Math.max(red, green, blue) - Math.min(red, green, blue) >= 45)
          return box.top + Math.floor(i / 4 / canvas.width) * box.height / canvas.height;
      }
      return Infinity;
    })).toBeLessThan(dockEdge - 4);
    const compactRanges = panel.getByRole("group", { name: locale === "en" ? "Price range" : "价格区间" }).getByRole("button");
    await expect(compactRanges).toHaveText(["3M", "YTD", "1Y"]);
    for (const control of [full, ...await compactRanges.all(), panel.getByRole("button", { name: locale === "en" ? "Candles" : "K 线", exact: true }),
      panel.getByRole("button", { name: locale === "en" ? "More chart actions" : "更多图表操作" })]) {
      expect((await control.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    }

    const more = panel.getByRole("button", { name: /More periods|更多区间/ });
    await more.press("Enter");
    const menu = page.getByRole("menu", { name: locale === "en" ? "More periods" : "更多区间" });
    await expect(menu.getByRole("menuitem")).toHaveText(["1D", "5D", "1M", locale === "en" ? "All" : "全部"]);
    await page.keyboard.press("Escape");
    await expect(more).toBeFocused();
    await more.click();
    await menu.getByRole("menuitem", { name: "1M" }).click();
    await expect(page).toHaveURL(/priceRange=1M/);
    await expect(more).toHaveAccessibleName(locale === "en" ? "More periods · 1M" : "更多区间 · 1M");
  });
}

test("short phone price controls keep focus while prices load", async ({ page, isMobile }) => {
  test.skip(!isMobile, "Short touch viewport.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.setViewportSize({ width: 375, height: 667 });
  const { promise: paused, resolve: finish } = Promise.withResolvers<void>();
  const request = page.waitForRequest(/\/api\/backend\/research\/NVDA\/prices\?/);
  await page.route("**/api/backend/research/NVDA/prices?**", async (route) => {
    await paused;
    await route.continue();
  });
  const panel = page.locator(".mx-tech-chart");
  const candles = panel.getByRole("button", { name: "Candles", exact: true });
  const chart = panel.locator("[data-tm-chart-ready]");
  try {
    await page.goto(technical);
    await request;
    await candles.focus();
    await expect(candles).toBeFocused();
    await expect(chart).toHaveCount(0);
  } finally {
    finish();
  }
  await expect(chart).toBeVisible();
  await expect(candles).toBeFocused();
});

test.describe("native seasonality printing", () => {
  test.use({ reducedMotion: "reduce" });

  test.beforeEach(async ({ page, browserName }) => {
    test.skip(browserName !== "chromium", "Native PDF capture requires Chromium.");
    try {
      execFileSync("pdftotext", ["-v"], { stdio: "ignore" });
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      test.skip(true, "Poppler is needed to inspect PDF text.");
    }
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  });

  test("a cold phone print keeps seasonality deferred and has no print notice", async ({ page }, info) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const requests: string[] = [];
    page.on("request", (request) => {
      if (/\/research\/NVDA\/lens\/technical\?.*detail=seasonality/.test(request.url())) requests.push(request.url());
    });
    await page.goto(technical, { waitUntil: "domcontentloaded" });
    await expect(page.locator(".mx-tech-chart [data-tm-chart-ready]")).toBeVisible();
    expect(await page.evaluate(() => window.scrollY)).toBe(0);
    expect(requests).toHaveLength(0);
    await expect(page.locator("#research-seasonality [data-tm-chart-ready]")).toHaveCount(0);

    const path = info.outputPath("technical-phone-cold.pdf");
    await page.pdf({ width: "390px", height: "844px", printBackground: true, path });
    const printed = execFileSync("pdftotext", ["-layout", path, "-"], { encoding: "utf8" });
    expect(printed).toContain("Monthly seasonality");
    expect(printed).not.toMatch(/Choose Print research|Seasonality is still unavailable|Worst month|Within-year price paths/i);
    expect(requests).toHaveLength(0);
  });

  for (const { width, height, deepLink } of [
    { width: 390, height: 844, deepLink: true },
    { width: 1440, height: 900, deepLink: false },
  ]) {
    test(`native print includes loaded seasonality at ${width} pixels`, async ({ page }, info) => {
      await page.setViewportSize({ width, height });
      await page.goto(technical + (deepLink ? "&technicalView=seasonality" : ""), { waitUntil: "domcontentloaded" });
      const seasonality = page.locator("#research-seasonality");
      await expect(seasonality.locator("[data-tm-chart-ready]")).toBeVisible();
      if (!deepLink) expect(await page.evaluate(() => window.scrollY)).toBe(0);

      const path = info.outputPath("technical-seasonality.pdf");
      const paper = deepLink ? { width: "390px", height: "844px" } : { format: "A4" };
      await page.pdf({ ...paper, path, printBackground: true });
      const printed = execFileSync("pdftotext", ["-layout", path, "-"], { encoding: "utf8" });
      expect(printed).toContain("Monthly seasonality");
      expect(printed).toMatch(/2025\s+[-+−]\d+\.\d+%/);
      expect(printed).toContain("Worst month");
      expect(printed).toContain("Within-year price paths");
    });
  }
});

test("an overflowing seasonality matrix adds only one stop to Tab navigation", async ({ page, isMobile }) => {
  test.skip(!isMobile, "Overflowing phone matrix.");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto(technical + "&technicalView=seasonality");
  const region = page.getByRole("region", { name: "Year-by-month return matrix" });
  await expect.poll(() => region.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeGreaterThan(0);
  const lastMonth = page.locator(".mx-month-cell").last();
  const entry = region.locator('button[tabindex="0"]');
  await lastMonth.focus();
  await page.keyboard.press("Tab");
  await expect(entry).toBeFocused();
  await page.keyboard.press("End");
  await expect(entry).toHaveAccessibleName(/ Dec /);
  await page.keyboard.press("Tab");
  // WebKit can skip button-like controls according to its Tab preference.
  // The next stop may vary, but it must exit this named matrix.
  expect(await region.evaluate((element) => {
    const active = element.ownerDocument.activeElement;
    return active !== element.ownerDocument.body && !element.contains(active);
  })).toBe(true);
  await page.keyboard.press("Shift+Tab");
  await expect(entry).toBeFocused();
});

test("Chinese price records localise column names", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "zh"));
  await page.goto(technical);
  const panel = page.locator(".mx-tech-chart");
  await panel.getByRole("button", { name: "行情与指标明细" }).click();
  const records = panel.getByRole("table", { name: "价格记录" });
  await expect(records.getByRole("columnheader")).toHaveText(["时间", "开盘", "最高", "最低", "收盘", "成交量", "RSI 14", "MACD", "信号线"]);
});

test("seasonality supports keyboard navigation and paginated selected year records", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto(technical + "&technicalView=seasonality");
  await expect(page.locator("#research-seasonality h2").first()).toBeFocused();
  const matrix = page.getByRole("table", { name: "Year-by-month return matrix" });
  const start = matrix.locator('button[tabindex="0"]');
  await expect(start).toHaveCount(1);
  const visible = await start.innerText();
  expect(await start.getAttribute("aria-label")).toMatch(/^[0-9]{4} Jan /);
  expect((await start.getAttribute("aria-label"))?.endsWith(visible)).toBe(true);
  await start.focus();
  await start.press("ArrowRight");
  await expect(matrix.getByRole("button", { name: / Feb / }).first()).toBeFocused();
  await page.keyboard.press("ArrowDown");
  const secondFebruary = matrix.getByRole("button", { name: / Feb / }).nth(1);
  await expect(secondFebruary).toBeFocused();
  await page.keyboard.press("Space");
  await expect(page.locator(".mx-season-detail h3")).toHaveText("Feb");
  await page.keyboard.press("Tab");
  await expect(secondFebruary).not.toBeFocused();
  await expect(start).toHaveCount(1);

  const trigger = page.getByRole("button", { name: "Selected year records" });
  const table = page.getByRole("table", { name: "Selected year records" });
  await expect(table).toHaveCount(0);
  await trigger.press("Enter");
  await expect(table.getByRole("rowheader")).toHaveCount(20);
  const firstDate = await table.getByRole("rowheader").first().innerText();
  await page.getByRole("button", { name: "Next page", exact: true }).click();
  await expect(table.getByRole("rowheader").first()).not.toHaveText(firstDate);
  await trigger.press("Space");
  await expect(table).toBeHidden();
  await expect(trigger).toBeFocused();
});

test("diagnosis opens one factor group and keeps the raw SMA links", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto(technical + "&technicalView=data");
  const diagnosis = page.locator("#research-data");
  await expect(diagnosis.getByRole("heading", { name: "Technical diagnosis" })).toBeFocused();
  const trend = diagnosis.getByRole("button", { name: /^Trend structure/ });
  const momentum = diagnosis.getByRole("button", { name: /^Momentum/ });
  await expect(trend).toHaveAttribute("aria-expanded", "true");
  await momentum.press("Enter");
  await expect(momentum).toBeFocused();
  await expect(momentum).toHaveAttribute("aria-expanded", "true");
  await expect(trend).toHaveAttribute("aria-expanded", "false");

  const original = diagnosis.locator("summary").filter({ hasText: "Original readings" });
  await original.press("Space");
  const readings = diagnosis.getByRole("heading", { name: "Technical data" });
  await expect(readings).toBeVisible();
  await diagnosis.getByRole("button", { name: "SMA50", exact: true }).click();
  await expect(page).toHaveURL(/priceRange=1Y/);
  await expect(page).toHaveURL(/highlightMa=sma50/);
});

test("docking MaxAI resizes the plot to its column and keeps chart keyboard readings", async ({ page, isMobile }) => {
  test.skip(isMobile, "Desktop sidebar docks beside the chart.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto(technical);
  const chart = page.locator(".mx-tech-chart [data-tm-chart-ready]");
  const surface = page.locator(".mx-tech-main");
  const readout = page.locator(".mx-tech-chart [data-chart-reading]");
  await expect(chart).toBeVisible();
  const original = (await chart.boundingBox())!.width;
  await page.locator("[data-assistant-trigger]").click();
  const sidebar = page.locator("#mx-assistant-panel");
  await expect(sidebar).toBeVisible();
  await expect.poll(async () => (await chart.boundingBox())!.width).toBeLessThan(original);
  const [plot, column, assistant] = await Promise.all([chart.boundingBox(), surface.boundingBox(), sidebar.boundingBox()]);
  expect(plot!.x + plot!.width).toBeLessThanOrEqual(column!.x + column!.width + 1);
  expect(plot!.x + plot!.width).toBeLessThanOrEqual(assistant!.x + 1);
  await chart.press("End");
  await expect(readout).toHaveAttribute("data-chart-reading", "selected");
  await chart.press("Escape");
  await expect(readout).toHaveAttribute("data-chart-reading", "latest");
  await sidebar.getByRole("button", { name: "Close sidebar" }).click();
  await expect.poll(async () => (await chart.boundingBox())!.width).toBeCloseTo(original, 0);
});
