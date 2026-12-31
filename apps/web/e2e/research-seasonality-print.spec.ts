import { expect, test, type Page } from "@playwright/test";
import { printResearchPdf, printSeasonality, requirePdfTextExtraction, seasonalityStrokeWidth } from "./seasonality-print";

test.use({ browserName: "chromium", reducedMotion: "no-preference" });
test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");

const technical = "/research?ticker=NVDA&view=technical";
const stockStroke = [239, 0, 160];
const benchmarkStroke = [0, 181, 90];

test.beforeEach(async ({ page, browserName, isMobile }) => {
  test.skip(!isMobile, "Cold phone view.");
  requirePdfTextExtraction(browserName);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
});

async function openColdTechnical(page: Page, suffix = "") {
  await page.goto(technical + suffix);
  await expect(page.locator(".mx-tech-chart [data-tm-chart-ready]")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Technical diagnosis" })).toBeVisible();
  await page.evaluate(({ stock, benchmark }) => {
    document.documentElement.style.setProperty("--chart-1", `rgb(${stock.join(",")})`);
    document.documentElement.style.setProperty("--chart-2", `rgb(${benchmark.join(",")})`);
  }, { stock: stockStroke, benchmark: benchmarkStroke });
  await expect(page.locator("#research-seasonality")).toHaveAttribute("data-print-ready", "true");
  expect(await page.evaluate(() => window.scrollY)).toBe(0);
  await expect(page.locator("#research-seasonality [data-tm-chart-ready]")).toHaveCount(0);
}

test("the first cold phone print has seasonality strokes and applies paper sizing", async ({ page }) => {
  await openColdTechnical(page);
  await page.addStyleTag({ content: "[data-print-chart][data-print-sizing] { max-inline-size: 220px !important; }" });
  await page.evaluate(() => window.addEventListener("beforeprint", () => {
    const plot = document.querySelector("#research-seasonality [data-print-chart]");
    document.documentElement.dataset.seasonalityPrintWidth = String(plot?.getBoundingClientRect().width);
  }, { once: true }));

  const pdf = await printSeasonality(page, { format: "A4" });
  expect(pdf.text).toMatch(/^\s*2025(?:\s+[-+−]\d+\.\d+%){12}\s*$/m);
  expect(seasonalityStrokeWidth(pdf, stockStroke)).toBeGreaterThan(90);
  const printWidth = Number(await page.locator("html").getAttribute("data-seasonality-print-width"));
  expect(printWidth).toBeGreaterThan(0);
  expect(printWidth).toBeLessThanOrEqual(220);
});

test("the first cold phone print includes the selected benchmark stroke", async ({ page }) => {
  await page.route("**/api/backend/research/SPY/prices?**", (route) => {
    const points = ["2024-12-31", "2025-01-02", "2025-12-31", "2026-01-02", "2026-06-01", "2026-11-02"]
      .map((date, index) => ({ date, close: 100 + index * 5 }));
    return route.fulfill({ json: { ticker: "SPY", currency: "USD", actualInterval: "1d", points } });
  });
  const prices = page.waitForResponse("**/api/backend/research/SPY/prices?**");
  await openColdTechnical(page, "&seasonBenchmark=SPY");
  await (await prices).finished();

  const pdf = await printSeasonality(page, { format: "A4" });
  expect(seasonalityStrokeWidth(pdf, benchmarkStroke)).toBeGreaterThan(100);
});

test("cold phone print waits for the displayed summary's seasonality revision", async ({ page }) => {
  let revision = "synthetic-first";
  const replacement = "synthetic-next";
  const first = Promise.withResolvers<void>();
  const intercepted = Promise.withResolvers<void>();
  const { promise: paused, resolve: release } = Promise.withResolvers<void>();
  await page.route("**/api/backend/research/shell*", async (route) => {
    const response = await route.fetch();
    const shell = await response.json();
    const instrument = shell.instruments.find((item: { ticker: string }) => item.ticker === "NVDA");
    instrument.lastRunId = revision;
    instrument.status = "running";
    await route.fulfill({ response, json: shell });
  });
  await page.route("**/api/backend/research/NVDA/lens/technical?**", async (route) => {
    const url = new URL(route.request().url());
    const runId = url.searchParams.get("revision");
    const detail = url.searchParams.get("detail");
    if (runId === "synthetic-first" && detail === "seasonality") {
      intercepted.resolve();
      await first.promise;
    }
    if (runId === replacement && detail === "seasonality") await paused;
    url.searchParams.delete("revision");
    const response = await route.fetch({ url: url.href });
    const lens = await response.json();
    lens.runId = runId;
    if (detail === "summary") lens.technical.score = runId === replacement ? 88 : 77;
    if (runId === replacement && detail === "seasonality") {
      const cell = lens.fundamentals.seasonalityMatrix.find((row: { year: number; month: number }) =>
        row.year === 2025 && row.month === 1);
      cell.return = 0.444;
    }
    await route.fulfill({ response, json: lens });
  });

  await page.goto(technical);
  const pending = "Seasonality data was not ready at print time.";
  try {
    await expect(page.locator(".mx-tech-number strong")).toHaveText("77");
    await intercepted.promise;
    await expect(page.locator("#research-seasonality [data-tm-chart-ready]")).toHaveCount(0);
    const pdf = await printResearchPdf(page, { format: "A4" });
    expect(pdf.text).toContain("Monthly seasonality");
    expect(pdf.text).not.toContain("Within-year price paths");
    expect(pdf.text).not.toMatch(/2025\s+[-+−]\d+\.\d+%/);
    console.log("PENDING PRINT EXPLAINED", pdf.text.includes(pending));
  } finally {
    first.resolve();
  }
  await expect(page.locator("#research-seasonality")).toHaveAttribute("data-print-ready", "true");
  await expect(page.locator(".mx-tech-number strong")).toHaveText("77");
  await printSeasonality(page, { format: "A4" });
  const isReplacement = (url: string) => url.includes(`detail=seasonality&revision=${replacement}`);
  try {
    const lensRequested = page.waitForRequest((request) => isReplacement(request.url()));
    revision = replacement;
    await expect(page.locator(".mx-tech-number strong")).toHaveText("88");
    await lensRequested;
    await expect(page.locator("#research-seasonality")).toHaveAttribute("data-print-ready", "false");
    const pdf = await printResearchPdf(page, { format: "A4" });
    expect(pdf.text).toContain("Monthly seasonality");
    expect(pdf.text).toContain("Seasonality data was not ready at print time.");
    expect(pdf.text).not.toMatch(/2025\s+[-+−]\d+\.\d+%/);
    expect(pdf.text).not.toContain("Within-year price paths");

    release();
    await expect(page.locator("#research-seasonality")).toHaveAttribute("data-print-ready", "true");
    const updated = await printSeasonality(page, { format: "A4" });
    expect(updated.text).not.toContain("Seasonality data was not ready at print time.");
    expect(updated.text).toMatch(/2025\s+\+44\.4%/);
  } finally {
    release();
  }
});
