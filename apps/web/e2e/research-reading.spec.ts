import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { join } from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { tapRecordsBottom } from "./chart-records";

const days = ["2026-10-01", "2026-10-02", "2026-10-05"];
const lens = {
  analyst: {
    asOf: "2026-10-05", reportingCurrency: "USD", providerRecommendationKey: "buy",
    priceTargets: { low: 85, median: 112, mean: 114, high: 138 },
    recommendations: [{ period: "0m", strongBuy: 3, buy: 5, hold: 4, sell: 1, strongSell: 0 }],
    upgradesDowngrades: [
      { index: "2026-10-03", firm: "Sample Research", currentPriceTarget: 109, action: "up" },
      { index: "2026-10-03", firm: "Sample Partners", currentPriceTarget: 111, action: "main" },
    ],
    fiscalPeriods: [{ period: "0q", endDate: "2026-12-26" }, { period: "0y", endDate: "2027-09-25" }],
    earningsEstimate: [{ period: "0q", avg: 2, low: 1.8, high: 2.2, yearAgoEps: 1.75, numberOfAnalysts: 13, currency: "USD" }],
    earningsEvents: [{ id: "event1", date: "2026-10-01", status: "reported", actualEps: 1.9, estimatedEps: 1.8 }],
  },
};

async function analystFixture(page: Page) {
  await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), ...lens } });
  });
  await page.route("**/api/backend/research/AAPL/prices?**", (route) => route.fulfill({ json: {
    ticker: "AAPL", currency: "USD", points: days.map((date, i) => ({ date, close: 100 + i })),
  } }));
}

/** Wide readings start with the index closed; these cases navigate with it pinned. */
async function openSectionIndex(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem("mx-research-index-open", "true");
    localStorage.setItem("mx-research-index-pinned", "true");
  });
}

function requirePdfTextExtraction(browserName: string) {
  test.skip(browserName !== "chromium", "PDF generation requires Chromium");
  try {
    execFileSync("pdftotext", ["-v"], { stdio: "ignore" });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    test.skip(true, "Install Poppler to extract A4 PDF text");
  }
}

async function readA4PdfText(page: Page, filename: string) {
  const path = test.info().outputPath(filename);
  const pdf = await page.pdf({ format: "A4", path });
  await test.info().attach(filename, { path, contentType: "application/pdf" });
  return execFileSync("pdftotext", ["-layout", "-", "-"], { input: pdf, encoding: "utf8" });
}

test.describe("research section navigation", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await openSectionIndex(page);
    await analystFixture(page);
  });

  test("a narrow section rail fits the sticky statement header offset at 125% text", async ({ page, browserName }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/research?ticker=AAPL&view=fundamentals");
    await page.addStyleTag({ content: "html { font-size: 125% !important; }" });
    const rail = page.locator(".mx-section-rail");
    const table = page.locator("#research-income [data-sticky-header]");
    await expect(table).toBeVisible();
    await expect(rail).toBeVisible();
    await expect.poll(() => rail.evaluate((node) => {
      const scrollport = node.closest(".mx-reading-layout")!.querySelector("#research-income [data-sticky-header]")!;
      return {
        railHeight: Math.round(node.getBoundingClientRect().height),
        headerOffset: Number.parseFloat(getComputedStyle(scrollport).getPropertyValue("--tm-table-rail-height")),
      };
    })).toEqual({ railHeight: 45, headerOffset: 45 });
    await expect(rail.getByRole("link").first()).toHaveCSS("padding", "12px 4px");
    await expect(page.locator(".mx-reading-sections")).toHaveCSS("row-gap", "20px");

    const header = table.locator("thead");
    const pinnedCell = header.locator("th").first();
    // WebKit computes table sections as static even when they are positioned.
    await expect(header).toHaveCSS("position", browserName === "webkit" ? "static" : "relative");
    await expect(pinnedCell).toHaveCSS("position", "sticky");
    await page.emulateMedia({ media: "print" });
    await expect(header).toHaveCSS("position", "static");
    await expect(header).toHaveCSS("translate", "none");
    await expect(pinnedCell).toHaveCSS("position", "static");
  });

  test("a single-period statement fits a 310px phone scrollport", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route(/\/api\/backend\/research\/AAPL\/lens\/fundamentals\?.*detail=full/, async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      await route.fulfill({ response, json: {
        ...data,
        financials: {
          ...data.financials,
          incomeStatement: [{ index: "Total Revenue", "2025-09-27": 3_000_000 }],
        },
      } });
    });
    await page.goto("/research?ticker=AAPL&view=fundamentals&financialMode=full&frequency=annual");
    const statement = page.locator("#research-full .mx-statements");
    const scrollport = page.locator("#research-full .mx-table-wrap").filter({ has: page.locator(".mx-statements") });
    await expect(statement.getByRole("columnheader")).toHaveCount(3);
    await scrollport.evaluate((node) => { node.style.width = "310px"; });
    await expect.poll(() => scrollport.evaluate((node) => ({
      viewport: node.clientWidth,
      content: node.scrollWidth,
      table: node.querySelector("table")!.offsetWidth,
    }))).toEqual({ viewport: 310, content: 310, table: 310 });
  });

  test("a compact forecast keeps its unavailable currency inline", async ({ page, isMobile }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: {
        ...await response.json(),
        analyst: {
          ...lens.analyst,
          earningsEstimate: lens.analyst.earningsEstimate.map((row) => ({ ...row, currency: null })),
        },
      } });
    });
    await page.goto("/research?ticker=AAPL&view=analyst&analystView=forecast");
    await page.addStyleTag({ content: "html { font-size: 125% !important; }" });
    await expect(page.locator(".mx-security-meta")).toHaveCSS("font-size", "15px");
    const forecasts = page.locator("#research-forecast");
    const empty = forecasts.getByRole("heading", { name: "No estimates for this period" });
    await expect(empty).toHaveCSS("font-size", "14px");
    await expect(empty).toHaveCSS("margin-bottom", "14px");
    const currency = forecasts.locator(".mx-compact-records h4 small").filter({ hasText: "Currency unavailable" });
    await expect(currency).toBeVisible();
    expect.soft(await currency.evaluate((node) => {
      const style = getComputedStyle(node);
      return { display: style.display, weight: style.fontWeight };
    })).toEqual({ display: "inline", weight: "600" });
    const forecastCell = forecasts.locator(".mx-forecast-table td").first();
    await expect(forecastCell).toHaveCSS("padding", "12px 5px");

    if (!isMobile) {
      await page.setViewportSize({ width: 1800, height: 900 });
      const wideCurrency = forecasts.locator(".mx-forecast-table thead small").filter({ hasText: "Currency unavailable" });
      await expect(wideCurrency).toBeVisible();
      await expect(wideCurrency).toHaveCSS("display", "block");
      await expect(wideCurrency).toHaveCSS("font-weight", "400");
      await expect(wideCurrency).toHaveCSS("margin-top", "2px");
      await expect(wideCurrency.locator("..")).toHaveCSS("padding", "12px 8px");
      await expect(forecastCell).toHaveCSS("padding", "12px 8px");
    }
  });

  test("the research avatar contains a rectangular company logo", async ({ page }) => {
    await page.route("**/api/logos/**", (route) => route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="24"><rect width="64" height="24" fill="navy"/></svg>',
    }));
    await page.goto("/research?ticker=AAPL");
    const logo = page.locator(".mx-company-logo img");
    await expect(logo).toBeVisible();
    await expect(logo).toHaveCSS("object-fit", "contain");
  });

  test("a London technical close keeps its pence unit and observation date", async ({ page }) => {
    await page.route("**/api/backend/research/shell*", async (route) => {
      const response = await route.fetch(), shell = await response.json();
      await route.fulfill({ response, json: { ...shell, instruments: [...shell.instruments, {
        ...shell.instruments[0], ticker: "ARCH.L", name: "Archive London", exchange: "LSE",
        held: false, watchlisted: true, isFund: false, brokerPrice: null,
      }] } });
    });
    await page.route("**/api/backend/research/ARCH.L/lens/technical?**", async (route) => {
      const response = await route.fetch({ url: route.request().url().replace("/ARCH.L/", "/AAPL/") });
      const lens = await response.json();
      await route.fulfill({ response, json: { ...lens, ticker: "ARCH.L", market: null, valuation: null,
        context: { ...lens.context, quote: { price: null, currency: "GBP", exchange: "LSE" } },
        technical: { ...lens.technical, ticker: "ARCH", price: 3100, currency: "GBp", asOf: "2026-02-03" },
      } });
    });
    await page.route("**/api/backend/research/ARCH.L/prices?**", (route) => route.fulfill({ json: {
      ticker: "ARCH.L", currency: "GBp", points: [{ date: "2026-02-03", close: 3100 }], actualInterval: "1d",
    } }));
    await page.goto("/research?ticker=ARCH.L&view=technical");
    const header = page.locator(".mx-security-price");
    await expect(header.locator("strong")).toHaveText("£31.00");
    await expect(header).toContainText(/3 Feb(?: 2026)? close/);
    await page.unrouteAll({ behavior: "wait" });
  });

  test("legacy links, keyboard navigation, Back and manual scrolling follow the section headings", async ({ page, isMobile }) => {
    await page.goto("/research?ticker=AAPL&view=analyst&analystView=forecast");
    const index = page.getByRole("navigation", { name: "On this page" });
    const forecast = index.getByRole("link", { name: "Earnings estimates" });
    await expect(page.locator("#research-forecast h2").first()).toBeFocused();
    await expect(forecast).toHaveAttribute("aria-current", "location");
    if (isMobile) {
      // Bookmarks land below both the current mobile shell bar and the section rail.
      const section = page.locator("#research-forecast");
      await expect.poll(() => section.evaluate((node) => Math.round(
        node.getBoundingClientRect().top
        - parseFloat(getComputedStyle(node).scrollMarginTop)
        - parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop),
      ))).toBe(0);
    }
    const ratings = index.getByRole("link", { name: "Ratings & targets" });
    await ratings.focus();
    await ratings.press("Enter");
    await expect(page.locator("#research-ratings h2").first()).toBeFocused();
    await expect(ratings).toHaveAttribute("aria-current", "location");
    await page.goBack();
    await expect(forecast).toHaveAttribute("aria-current", "location");
    await page.keyboard.press("End");
    await expect(index.getByRole("link", { name: "Institutional actions" })).toHaveAttribute("aria-current", "location");
    await expect(forecast).not.toHaveAttribute("aria-current", "location");
    // The index stays operable after scrolling, including when a side panel takes space.
    if (!isMobile) {
      await page.locator(".mx-reading-container").evaluate((section) => { section.style.maxWidth = "760px"; });
      await expect(index).toHaveCSS("display", "flex");
    }
    await index.getByRole("link", { name: "Earnings events" }).click();
    await expect(page.locator("#research-events h2")).toBeFocused();
    if (isMobile) {
      const events = page.getByRole("region", { name: "Earnings calendar" });
      for (const width of [320, 360, 390, 430]) {
        await page.setViewportSize({ width, height: 844 });
        await expect(events.locator("dt").filter({ hasText: "Event date" })).toBeVisible();
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      }
      await forecast.click();
      await expect(page.locator("#research-forecast h2").first()).toBeFocused();
    }
  });

  test("forecast dates remain readable on touch and with a fine-pointer keyboard", async ({ page, isMobile }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/research?ticker=AAPL&view=analyst&estimateFrequency=year");
    const panel = page.locator("#research-forecast");
    const quarterly = panel.getByRole("button", { name: "Quarterly", exact: true });
    if (isMobile) {
      await quarterly.tap();
      const fiscalPeriod = panel.getByRole("heading", { name: "FY27 Q1", exact: true });
      await expect(fiscalPeriod).toBeVisible();
      await expect(fiscalPeriod.locator("..").getByText("Quarter ending 26 Dec 2026", { exact: true })).toBeVisible();
    } else {
      await quarterly.press("Enter");
      const period = panel.getByRole("heading", { name: "FY27 Q1", exact: true }).locator("abbr");
      await period.focus();
      await page.keyboard.press("Shift+Tab");
      await page.keyboard.press("Tab");
      await expect(period).toBeFocused();
      await expect(page.getByRole("tooltip", { name: "Quarter ending 26 Dec 2026" })).toBeVisible();
      await period.press("Escape");
      await expect(page.getByRole("tooltip")).toHaveCount(0);
      await expect(period).toBeFocused();
    }
  });

  for (const filter of ["estimateFrequency=year", "forecastPeriod=%2B1q"]) {
    test("forecast bookmark " + filter + " lands on estimates", async ({ page }) => {
      await page.goto("/research?ticker=AAPL&view=analyst&" + filter);
      await expect(page.locator("#research-forecast h2").first()).toBeFocused();
    });
  }

  test("returning from Valuation opens Ratings after a legacy forecast bookmark", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=analyst&forecastPeriod=%2B1q");
    await expect(page.locator("#research-forecast h2").first()).toBeFocused();
    await page.getByRole("tab", { name: "Valuation", exact: true }).click();
    await expect(page.locator("#research-history")).toBeAttached();
    await page.getByRole("tab", { name: /Estimates/ }).click();
    await expect(page.getByRole("link", { name: "Ratings & targets" })).toHaveAttribute("aria-current", "location");
    await expect(page.locator("#research-ratings h2").first()).not.toBeFocused();
  });

  test("arrow keys move focus along the research lenses, and Enter or Space opens one with one history entry", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=technical");
    const tabs = page.getByRole("tablist", { name: "Research perspectives" });
    const price = tabs.getByRole("tab", { name: "Price & technicals" });
    const estimates = tabs.getByRole("tab", { name: /Estimates/ });
    const valuation = tabs.getByRole("tab", { name: "Valuation" });
    const panel = page.getByRole("tabpanel");
    await expect(panel).toHaveAttribute("aria-labelledby", (await price.getAttribute("id"))!);
    const lenses: string[] = [];
    page.on("request", (request) => {
      const lens = /\/research\/AAPL\/lens\/(\w+)/.exec(request.url())?.[1];
      if (lens && lens !== "technical") lenses.push(lens);
    });
    const entries = await page.evaluate(() => history.length);
    // Arrows, Home and End only move focus: no other lens loads and the address stays.
    await price.press("ArrowRight");
    await expect(estimates).toBeFocused();
    await page.keyboard.press("ArrowRight");
    await expect(valuation).toBeFocused();
    await page.keyboard.press("End");
    await expect(tabs.getByRole("tab").last()).toBeFocused();
    await page.keyboard.press("Home");
    await expect(tabs.getByRole("tab").first()).toBeFocused();
    await expect(price).toHaveAttribute("aria-selected", "true");
    await expect(page).toHaveURL(/view=technical/);
    expect(lenses).toEqual([]);
    expect(await page.evaluate(() => history.length)).toBe(entries);
    // Enter opens the focused lens, once; the tab and its panel name each other.
    await estimates.focus();
    await page.keyboard.press("Enter");
    await expect(estimates).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("link", { name: "Ratings & targets" })).toHaveAttribute("aria-current", "location");
    await expect(estimates).toBeFocused();
    await expect(estimates).toHaveAttribute("aria-controls", (await panel.getAttribute("id"))!);
    await expect(panel).toHaveAttribute("aria-labelledby", (await estimates.getAttribute("id"))!);
    expect(await page.evaluate(() => history.length)).toBe(entries + 1);
    // Space does the same, and Back returns to the lens before.
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press(" ");
    await expect(valuation).toHaveAttribute("aria-selected", "true");
    await expect(page.locator("#research-history")).toBeAttached();
    expect(await page.evaluate(() => history.length)).toBe(entries + 2);
    expect(lenses.filter((lens) => !["analyst", "valuation"].includes(lens))).toEqual([]);
    await page.goBack();
    await expect(estimates).toHaveAttribute("aria-selected", "true");
    await page.getByRole("link", { name: "Ratings & targets" }).press("Enter");
    await expect(page.locator("#research-ratings h2").first()).toBeFocused();
  });

  test("Tab and Shift+Tab leave the lenses from the tab the arrows reached, and come back to the open one", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=analyst");
    const tabs = page.getByRole("tablist", { name: "Research perspectives" });
    const estimates = tabs.getByRole("tab", { name: /Estimates/ });
    const onTab = () => page.evaluate(() => document.activeElement?.getAttribute("role") === "tab");
    // The reading has rendered, so the elements around the list stay put while focus moves.
    await expect(page.getByRole("link", { name: "Ratings & targets" })).toHaveAttribute("aria-current", "location");
    // Charts mount as the reader approaches them. Mount the first one, so focus leaving the list
    // cannot bring a new focusable chart in between.
    await page.locator(".mx-target-chart").scrollIntoViewIfNeeded();
    const chart = page.getByRole("group", { name: /^Historical prices and analyst target range/ });
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
    await estimates.focus();
    // Before the open lens: the tab stop follows focus, so Tab leaves the list forwards.
    await page.keyboard.press("Home");
    await expect(tabs.getByRole("tab").first()).toBeFocused();
    await expect(tabs.getByRole("tab").first()).toHaveAttribute("tabindex", "0");
    await expect(estimates).toHaveAttribute("tabindex", "-1");
    await page.keyboard.press("Tab");
    expect(await onTab()).toBe(false);
    // Coming back lands on the open lens.
    await page.keyboard.press("Shift+Tab");
    await expect(estimates).toBeFocused();
    // After it: Shift+Tab leaves the list backwards, and Tab comes back to the open lens.
    await page.keyboard.press("End");
    await expect(tabs.getByRole("tab").last()).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    expect(await onTab()).toBe(false);
    await page.keyboard.press("Tab");
    await expect(estimates).toBeFocused();
    // Nothing opened on the way.
    await expect(estimates).toHaveAttribute("aria-selected", "true");
    await expect(page).toHaveURL(/view=analyst/);
  });

  test("estimates read each figure one way: surprises in their colour, amounts with their currency", async ({ page }) => {
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), analyst: {
        ...lens.analyst,
        earningsHistory: [
          { quarter: "2026-06-27T00:00:00", epsActual: 1.9, epsEstimate: 1.8, surprisePercent: 0.0556 },
          { quarter: "2026-09-26T00:00:00", epsActual: 1.7, epsEstimate: 1.75, surprisePercent: -0.0286 },
        ],
        revenueEstimate: [{ period: "0q", avg: 120e9, low: 115e9, high: 125e9, yearAgoRevenue: 110e9, growth: 0.091, numberOfAnalysts: 20, currency: "USD" }],
        epsTrend: [{ period: "0q", current: 2.003, "7daysAgo": 2.002, "30daysAgo": 2.001, "60daysAgo": 2, "90daysAgo": 1.989 }],
      } } });
    });
    await page.goto("/research?ticker=AAPL&view=analyst&analystView=forecast");
    const estimates = page.locator(".mx-panel").filter({ has: page.getByRole("heading", { name: "Earnings & revenue estimates" }) });
    // Every amount carries its currency, so no code stands alone in the panel. Phones read the same
    // figures as records, and browsers differ only in the suffix.
    await expect(estimates).toContainText(/US\$120(bn|B)/);
    await expect(estimates.getByText("USD", { exact: true })).toHaveCount(0);
    // The table writes a beat or miss as the chart's reading does: signed, and green or red.
    await page.getByRole("button", { name: "Quarterly readings", exact: true }).press("Space");
    const readings = page.getByRole("region", { name: "Quarterly EPS details" });
    await expect(readings.locator(".mx-up")).toHaveText(["+0.10", "+5.56%"]);
    await expect(readings.locator(".mx-down")).toHaveText(["\u22120.05", "\u22122.86%"]);
    // The 90-day revision is coloured the same way.
    await page.getByRole("button", { name: "Readings and basis", exact: true }).press("Enter");
    await expect(page.getByText("90-day EPS estimate change").locator(".mx-up")).toHaveText("+0.7%");
  });

  test("changing forecast frequency keeps focus on the filter, and its bookmark focuses Estimates", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=analyst");
    const annual = page.getByRole("button", { name: "Annual", exact: true });
    await annual.press("Enter");
    await expect(annual).toHaveAttribute("aria-pressed", "true");
    await expect(annual).toBeFocused();
    const bookmark = page.url();
    await page.goto("/");
    await page.goto(bookmark);
    await expect(page.locator("#research-actions")).toContainText("Sample Research");
    await expect(annual).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator("#research-forecast h2").first()).toBeFocused();
    await page.unrouteAll({ behavior: "wait" });
  });

  test("a clamped event jump stays current until the reader scrolls", async ({ page, isMobile }) => {
    test.skip(isMobile, "The short sections both fit in a desktop viewport.");
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    await page.route("**/api/backend/research/AAPL/prices?**", async (route) => { await gate; await route.fallback(); });
    await page.goto("/research?ticker=AAPL&view=analyst");
    const nav = page.getByRole("navigation", { name: "On this page" });
    const events = nav.getByRole("link", { name: "Earnings events" });
    const ratings = page.locator("#research-ratings");
    const pageEndGap = () => page.evaluate(() => document.documentElement.scrollHeight - scrollY - innerHeight);
    // Model an earlier section shrinking after a clamped jump.
    await ratings.evaluate((section) => { section.style.paddingBottom = "80px"; });
    await events.click();
    await expect(page.locator("#research-events h2")).toBeFocused();
    await expect(events).toHaveAttribute("aria-current", "location");
    await expect.poll(pageEndGap).toBeLessThanOrEqual(1);
    await page.keyboard.press("End");
    release();
    await expect(page.locator(".mx-price-context-status")).toHaveCount(0);
    await expect(page.locator(".mx-target-chart").getByRole("group", { name: /^Historical prices/ })).toHaveAttribute("data-tm-chart-ready", "true");
    const beforeResize = await page.evaluate(() => document.documentElement.scrollHeight);
    await ratings.evaluate((section) => { section.style.paddingBottom = ""; });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollHeight)).toBeLessThan(beforeResize);
    // The browser clamps scrollY to the new bottom when the earlier section shrinks.
    await expect.poll(pageEndGap).toBeLessThanOrEqual(1);
    // Grow the final section so the same viewport is above the bottom and above the Events
    // scroll-tracking threshold. A cleared pin would now select an earlier section.
    const unpinnedSection = await page.evaluate(async () => {
      const events = document.querySelector<HTMLElement>("#research-events")!;
      document.documentElement.style.overflowAnchor = "none";
      events.style.paddingBottom = "120vh";
      events.style.marginTop = "100vh";
      await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
      const sections = Array.from(document.querySelectorAll<HTMLElement>(".mx-reading-sections [id^=research-]"));
      const shellPadding = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
      const threshold = shellPadding + parseFloat(getComputedStyle(sections[0]).scrollMarginTop) + Math.min(innerHeight / 10, 80);
      return sections.findLast((section) => section.getBoundingClientRect().top <= threshold)?.id ?? sections[0].id;
    });
    await expect.poll(pageEndGap).toBeGreaterThan(1);
    expect(unpinnedSection).toBeDefined();
    expect(unpinnedSection).not.toBe("research-events");
    await expect(events).toHaveAttribute("aria-current", "location");
    // A real reader gesture ends the pinned jump and resumes normal scroll tracking.
    await page.mouse.wheel(0, -160);
    await expect(events).not.toHaveAttribute("aria-current", "location");
    await page.keyboard.press("Home");
    await expect(nav.getByRole("link", { name: "Ratings & targets" })).toHaveAttribute("aria-current", "location");
  });

  test("snapshot and split-adjusted firm targets use pounds alongside pound prices", async ({ page }) => {
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch(), data = await response.json();
      await route.fulfill({ response, json: { ...data, context: { ...data.context,
        quote: { ...data.context.quote, price: 4.25, currency: "GBP", quoteUnit: "GBp", asOf: days[2] } },
        analyst: { ...lens.analyst, priceTargets: { median: 450, high: 495, low: 419 },
          upgradesDowngrades: [{ index: days[0], firm: "Before Split", currentPriceTarget: 920 },
            { index: days[1], firm: "On Split", currentPriceTarget: 470 }] } } });
    });
    await page.route("**/api/backend/research/AAPL/prices?**", (route) => route.fulfill({ json: {
      ticker: "AAPL", currency: "GBP", events: [{ date: days[1], kind: "split", value: 2 }],
      points: days.map((date) => ({ date, close: 4.25 })),
    } }));
    await page.goto("/research?ticker=AAPL&view=analyst");
    const summary = page.locator(".mx-target-summary");
    await expect(summary).toContainText("£4.50");
    await expect(summary).toContainText("+5.9%");
    const chart = page.getByRole("group", { name: /^Historical prices/ });
    await page.locator(".mx-target-chart").scrollIntoViewIfNeeded();
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await chart.press("Home");
    const reading = page.locator(".mx-target-chart .mx-chart-readout-values");
    await expect(reading).toContainText("Before Split · Target 4.60");
    await chart.press("ArrowRight");
    await expect(reading).toContainText("On Split · Target 4.70");
    await expect(page.locator("#research-actions")).toContainText("£9.20");
  });

  for (const coverage of ["complete", "stale"] as const) {
    test("an older target snapshot with " + coverage + " split coverage keeps dated amounts and verifies the upside", async ({ page }) => {
      await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
        const response = await route.fetch(), data = await response.json();
        await route.fulfill({ response, json: { ...data, context: { ...data.context,
          quote: { ...data.context.quote, price: 4.25, currency: "GBP", quoteUnit: "GBp", asOf: days[2] } },
          analyst: { ...lens.analyst, asOf: days[0], priceTargets: { median: 900 } } } });
      });
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      await page.route("**/api/backend/research/AAPL/prices?**", async (route) => {
        await gate;
        await route.fulfill({ json: { ticker: "AAPL", currency: "GBP",
          points: (coverage === "complete" ? days : days.slice(0, 1)).map((date) => ({
            date, close: 4.25, split: date === days[1] ? 2 : 0,
          })) } });
      });
      await page.goto("/research?ticker=AAPL&view=analyst");
      const summary = page.locator(".mx-target-summary");
      await expect(summary).toBeVisible();
      await expect.soft(summary).toContainText("£9.00", { timeout: 500 });
      await expect.soft(summary).not.toContainText("%");
      await expect(page.locator(".mx-target-dateline")).toContainText("£4.25");
      release();
      await expect(page.locator(".mx-price-context-status")).toHaveCount(0);
      if (coverage === "complete") {
        await expect(summary).toContainText("£4.50");
        await expect(summary).toContainText("+5.9%");
        await expect(page.getByText("Forward target snapshot")).toBeVisible();
      } else {
        await expect(summary).toContainText("£9.00");
        await expect(summary).not.toContainText("%");
        const badge = summary.getByText("Price comparison unavailable");
        await expect(badge).toHaveAttribute("data-slot", "badge");
        await expect(badge).toHaveCSS("max-inline-size", "100%");
        // The target aligns with the last verified close, even though the later spot comparison is unavailable.
        await expect(page.getByText("Forward target snapshot")).toBeVisible();
        await expect(page.locator(".mx-target-chart-heading time")).toHaveAttribute("datetime", days[0]);
        await expect(page.locator(".mx-target-dateline")).toContainText("£4.25");
      }
      const details = page.getByRole("button", { name: "Price target details" });
      await details.press("Enter");
      const table = page.getByRole("table", { name: "Price target details" });
      await expect(table).toBeVisible();
      await expect(table).toHaveCSS("border-collapse", "collapse");
      await expect(table).toHaveCSS("font-size", "12px");
      await details.press("Space");
      await expect(details).toBeFocused();
      await expect(details).toHaveAttribute("aria-expanded", "false");
    });
  }

  test("a later confirmed split puts both older dated amounts on the chart's share basis", async ({ page }) => {
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch(), data = await response.json();
      await route.fulfill({ response, json: { ...data, context: { ...data.context,
        quote: { ...data.context.quote, price: 8.5, currency: "GBP", quoteUnit: "GBp", asOf: days[0] } },
        analyst: { ...lens.analyst, asOf: days[0], priceTargets: { median: 900 } } } });
    });
    await page.route("**/api/backend/research/AAPL/prices?**", (route) => route.fulfill({ json: {
      ticker: "AAPL", currency: "GBP",
      points: days.map((date) => ({ date, close: 4.25, split: date === days[1] ? 2 : 0 })),
    } }));
    await page.goto("/research?ticker=AAPL&view=analyst");
    await expect(page.locator(".mx-target-summary")).toContainText("£4.50");
    await expect(page.locator(".mx-target-summary")).toContainText("+5.9%");
    await expect(page.locator(".mx-target-dateline")).toContainText("£4.25");
  });

  test("post-split announcements stay readable without changing a pre-split price chart", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    let median = 450, firmTarget = 460, covered = true;
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch(), data = await response.json();
      await route.fulfill({ response, json: { ...data, context: { ...data.context,
        quote: { ...data.context.quote, price: 4.25, currency: "GBP", quoteUnit: "GBp", asOf: days[2] } },
        analyst: { ...lens.analyst, asOf: days[2], priceTargets: { low: median - 10, median, high: median + 10 },
          upgradesDowngrades: [{ index: days[2], firm: "Post Split Research", currentPriceTarget: firmTarget }] } } });
    });
    await page.route("**/api/backend/research/AAPL/prices?**", (route) => route.fulfill({ json: {
      ticker: "AAPL", currency: "GBP", points: covered
        ? days.map((date) => ({ date, close: 4.25, split: date === days[2] ? 2 : 0 }))
        : days.slice(0, 2).map((date) => ({ date, close: 8.5 })),
    } }));
    const chart = page.locator(".mx-target-chart");
    const readout = chart.locator(".mx-chart-readout-values");
    const draw = async () => {
      await page.goto("/research?ticker=AAPL&view=analyst");
      await chart.scrollIntoViewIfNeeded();
      await expect(chart.getByRole("group", { name: /^Historical prices/ })).toHaveAttribute("data-tm-chart-ready", "true");
      await expect(readout).toContainText("Post Split Research · Target " + (firmTarget / 100).toFixed(2));
      await page.evaluate(async () => {
        await document.fonts.ready;
        await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
      });
      const pixels = await chart.locator("canvas").first().evaluate((canvas: HTMLCanvasElement) => canvas.toDataURL());
      return createHash("sha256").update(pixels).digest("hex");
    };
    const withSplit = await draw();
    await expect(page.locator(".mx-target-key")).toBeVisible();
    const help = page.getByRole("button", { name: "Price & expectations explained" });
    const helpDialog = page.getByRole("dialog");
    await help.press("Enter");
    await expect(helpDialog).toContainText("The right shows current analyst targets");
    await page.keyboard.press("Escape");
    await expect(helpDialog).toBeHidden();
    firmTarget = 800;
    expect(await draw()).not.toBe(withSplit);
    covered = false;
    firmTarget = 460;
    const pricesOnly = await draw();
    // Changing only the unverified snapshot, then only the unverified firm target,
    // must leave the price scale, range, labels and scatter pixels identical.
    median = 1500;
    expect.soft(await draw()).toBe(pricesOnly);
    firmTarget = 50;
    expect.soft(await draw()).toBe(pricesOnly);
    median = 450;
    firmTarget = 460;
    await draw();
    await expect(page.locator(".mx-target-summary")).toContainText("£4.50");
    await expect(page.locator(".mx-target-summary")).toContainText("+5.9%");
    await expect(page.locator("#research-actions")).toContainText("£4.60");
    await expect(page.locator(".mx-target-key")).toBeHidden();
    await expect(page.getByText("Forward target snapshot")).toBeHidden();
    await expect(page.locator(".mx-target-chart-heading time")).toHaveAttribute("datetime", days[2]);
    await chart.getByRole("group", { name: /^Historical prices/ }).press("End");
    await expect(readout).toContainText("5 Oct");
    await expect(readout).toContainText("Post Split Research · Target 4.60 · as announced");
    await expect(readout).not.toContainText("Close");
    await help.press("Enter");
    await expect(helpDialog).toBeVisible();
    await expect(helpDialog).toContainText("firm targets on their announcement dates");
    await expect(helpDialog).not.toContainText("The right shows current analyst targets");
  });

  test("target-only dates after the last close run through the snapshot date", async ({ page }) => {
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), analyst: {
        ...lens.analyst, asOf: "2026-10-07T12:00:00Z", upgradesDowngrades: [
          { index: "2026-10-06", firm: "Later Research", currentPriceTarget: 110 },
          { index: "2026-10-08", firm: "Future Research", currentPriceTarget: 200 },
        ] } } });
    });
    await page.goto("/research?ticker=AAPL&view=analyst");
    const chart = page.getByRole("group", { name: /^Historical prices/ });
    await page.locator(".mx-target-chart").scrollIntoViewIfNeeded();
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await chart.press("End");
    const reading = page.locator(".mx-target-chart .mx-chart-readout-values");
    await expect(reading).toContainText("Later Research · Target 110.00");
    await expect(reading).not.toContainText("Close");
  });

  test("revisions and the calendar keep their distinct readings", async ({ page }) => {
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), nextEarningsDate: "2030-02-14",
        analyst: { ...lens.analyst, epsTrend: [{ period: "0q", current: 2.6, "90daysAgo": 2 }] } } });
    });
    await page.goto("/research?ticker=AAPL&view=analyst");
    const revisions = page.locator(".mx-panel").filter({ has: page.getByRole("heading", { name: "EPS estimate revisions" }) });
    await revisions.getByRole("button", { name: "Readings and basis" }).click();
    await expect.soft(revisions).toContainText("+30.0%");
    await expect(page.locator("#research-events")).toContainText("14 Feb 2030 · Estimated date");
  });

  test("earnings state, paging and price actions follow the same dated records", async ({ page, isMobile }) => {
    const date = "2030-02-14";
    await page.route("**/api/backend/research/AAPL/lens/overview?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), nextEarningsDate: date } });
    });
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch();
      const history = Array.from({ length: 21 }, (_, i) => ({
        id: "reported-" + i, date: "2026-10-" + String(21 - i).padStart(2, "0"),
        status: "reported", actualEps: 1.9, estimatedEps: 1.8,
      }));
      await route.fulfill({ response, json: {
        ...await response.json(), nextEarningsDate: date, analyst: {
          ...lens.analyst, earningsEvents: [
            { id: "upcoming", date, status: "provider-estimate", estimatedEps: 2.88 }, ...history,
          ],
        },
      } });
    });
    await page.goto("/research?ticker=AAPL&view=overview");
    const next = page.getByRole("button", { name: /Next report.*14 Feb 2030.*Estimated date/ });
    await next.press("Enter");
    const panel = page.locator("#research-events");
    const pager = panel.getByRole("navigation", { name: "Earnings calendar · Record pages" });
    await expect(pager).toBeVisible();

    if (!isMobile) {
      const wrapper = pager.locator("..");
      await expect(wrapper).toHaveCSS("display", "block");
      await expect(wrapper).toHaveClass(/\btm-table-wide\b/);
    }

    if (isMobile) {
      await page.setViewportSize({ width: 390, height: 844 });
      const records = panel.getByRole("region", { name: "Earnings calendar" });
      const upcoming = records.locator(":scope > section").first();
      await expect(upcoming).toContainText("Estimated date");
      const estimate = upcoming.locator("dl > div").filter({ has: page.getByText("Estimated EPS", { exact: true }) });
      await expect(estimate.locator("dd")).toHaveText("2.88");
      await expect(upcoming.getByText("Time", { exact: true })).toHaveCount(0);
      await expect(upcoming.getByText("EPS · USD", { exact: true })).toHaveCount(0);
      const pageTwo = pager.getByRole("button", { name: "2", exact: true });
      await expect(pageTwo).toBeVisible();
      const nextPage = pager.getByRole("button", { name: "Next page" });
      await nextPage.focus();
      await nextPage.press("Tab");
      await expect(pager.getByRole("button", { name: "Last page" })).toBeFocused();
      await page.keyboard.press("Tab");
      await expect(upcoming.getByRole("button", { name: "14 Feb 2030" })).toBeFocused();
      await page.keyboard.press("Shift+Tab");
      await expect(pager.getByRole("button", { name: "Last page" })).toBeFocused();
      await pageTwo.tap();
      await expect(pageTwo).toHaveAttribute("aria-current", "page");
      const reported = records.locator(":scope > section").first();
      await expect(reported).toContainText("Reported");
      await expect(reported).toContainText("+0.10");
      const details = reported.getByRole("button", { name: "Details", exact: true });
      await details.press("Space");
      await expect(reported.getByText("Estimated EPS")).toBeVisible();
      await expect(reported.getByRole("button", { name: "View price" })).toBeVisible();
      await details.press("Space");
      await expect(details).toBeFocused();
      await expect(reported.getByRole("button", { name: "View price" })).toHaveCount(0);
      await pager.getByRole("button", { name: "Previous page" }).press("Enter");
      await upcoming.getByRole("button", { name: "Details", exact: true }).press("Enter");
      await expect(upcoming.getByText("Estimated EPS")).toBeVisible();
      await expect(upcoming.getByRole("button", { name: "View price" })).toHaveCount(0);
    } else {
      const upcoming = panel.getByRole("row", { name: /14 Feb 2030/ });
      await expect(upcoming).toContainText("Estimated date");
      await expect(upcoming.getByRole("button", { name: "View price" })).toHaveCount(0);
    }
    await panel.getByRole("button", { name: "14 Feb 2030" }).press("Enter");
    await expect(page).toHaveURL(/eventId=upcoming/);
    await panel.getByRole("button", { name: "All events" }).press("Enter");
    await expect(page).not.toHaveURL(/eventId=/);
  });

  test("a past earnings estimate links to the dated price history", async ({ page, isMobile }) => {
    await page.route("**/api/backend/research/AAPL/lens/analyst?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), analyst: {
        ...lens.analyst,
        earningsEvents: [{ id: "past-estimate", date: days[1], status: "provider-estimate", estimatedEps: 1.8 }],
      }} });
    });
    await page.goto("/research?ticker=AAPL&view=analyst&analystView=events");
    const event = page.getByRole("region", { name: "Earnings calendar", exact: true });
    if (isMobile) await event.getByRole("button", { name: "Details", exact: true }).tap();
    await event.getByRole("button", { name: "View price", exact: true }).click({ timeout: 3000 });
    await expect(page).toHaveURL(/view=technical.*eventId=past-estimate.*eventDate=2026-10-02/);
    const chart = page.getByRole("group", { name: "AAPL · Price, volume and indicators" });
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await chart.press("Home");
    await chart.press("ArrowRight");
    await expect(page.locator(".mx-chart-readout-values").first()).toContainText("101.00");
  });

  for (const width of [320, 390]) {
    test("the chart and its legend reserve their phone height at " + width, async ({ page, isMobile }) => {
      test.skip(!isMobile, "The phone label wraps.");
      await page.setViewportSize({ width, height: 844 });
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      await page.route("**/api/backend/research/AAPL/prices?**", async (route) => { await gate; await route.fallback(); });
      await page.goto("/research?ticker=AAPL&view=analyst");
      const heading = page.locator(".mx-target-chart-heading");
      await expect(heading).toBeVisible();
      const before = await heading.boundingBox();
      const chart = page.locator(".mx-target-chart");
      const beforeChart = await chart.boundingBox();
      const dateline = page.locator(".mx-target-dateline");
      const beforePrice = await dateline.evaluate((node) => node.getBoundingClientRect().top + window.scrollY);
      release();
      await expect(heading).toContainText("Firm targets");
      await expect(page.locator(".mx-price-context-status")).toHaveCount(0);
      expect((await heading.boundingBox())!.height).toBe(before!.height);
      expect((await chart.boundingBox())!.height).toBe(beforeChart!.height);
      expect(await dateline.evaluate((node) => node.getBoundingClientRect().top + window.scrollY)).toBeCloseTo(beforePrice, 0);
    });
  }

  test("the close line connects Friday and Monday across a target-only Saturday", async ({ page }) => {
    await page.addInitScript((scheme) => localStorage.setItem("mantine-color-scheme-value", scheme), "light");
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "light" });
    await page.route("**/api/backend/research/AAPL/prices?**", (route) => route.fulfill({ json: {
      ticker: "AAPL", currency: "USD", points: [{ date: days[1], close: 100 }, { date: days[2], close: 120 }],
    } }));
    await page.goto("/research?ticker=AAPL&view=analyst");
    await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", "light");
    const chart = page.locator(".mx-target-chart");
    await chart.scrollIntoViewIfNeeded();
    await expect(chart.getByRole("group", { name: /^Historical prices/ })).toHaveAttribute("data-tm-chart-ready", "true");
    // Only the closing-price stroke uses cobalt inside the middle of the historical plot.
    await expect.poll(() => chart.locator("canvas").first().evaluate((canvas: HTMLCanvasElement) => {
      const x = Math.floor(canvas.width * 0.4);
      const pixels = canvas.getContext("2d")!.getImageData(x, 0, 1, canvas.height).data;
      for (let i = 0; i < pixels.length; i += 4) {
        if (pixels[i + 2] > pixels[i] + 80 && pixels[i + 3] > 100) return true;
      }
      return false;
    })).toBe(true);
  });

  test("a target on a non-trading day shares the price timeline and keeps both firms", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=analyst");
    const chart = page.getByRole("group", { name: /^Historical prices and analyst target range/ });
    await page.locator(".mx-target-chart").scrollIntoViewIfNeeded();
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await chart.press("End");
    await chart.press("ArrowLeft");
    const reading = page.locator(".mx-target-chart .mx-chart-readout-values");
    await expect(reading).toContainText("3 Oct");
    await expect(reading).toContainText("Sample Research · Target 109.00");
    await expect(reading).toContainText("Sample Partners · Target 111.00");
    await expect(reading).not.toContainText("Close");
    await expect(page.getByRole("group", { name: "Historical firm targets" })).toHaveCount(0);
  });

  test("price, diagnosis and seasonality read as one page", async ({ page }) => {
    const seasonality: string[] = [];
    page.on("request", (request) => {
      if (/\/research\/AAPL\/lens\/technical\?.*detail=seasonality/.test(request.url())) seasonality.push(request.url());
    });
    await page.goto("/research?ticker=AAPL&view=technical&technicalView=seasonality");
    const index = page.getByRole("navigation", { name: "On this page" });
    await expect(index.getByRole("link")).toHaveText(["Price", "Technical diagnosis", "Seasonality"]);
    await expect(page.locator("#research-seasonality h2").first()).toBeFocused();
    await expect(page.locator("#research-seasonality")).toContainText("Monthly seasonality");
    expect(seasonality.length).toBeGreaterThan(0);
    await index.getByRole("link", { name: "Technical diagnosis" }).click();
    await expect(page.locator("#research-data h2").first()).toBeFocused();
    await expect(index.getByRole("link", { name: "Technical diagnosis" })).toHaveAttribute("aria-current", "location");
    await expect(page.getByRole("tab", { name: "Seasonality" })).toHaveCount(0);
  });

  test("a long income statement pans sideways in page flow with period context", async ({ page, isMobile }) => {
    test.skip(!isMobile, "Narrow matrix");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/research?ticker=NVDA&view=fundamentals");
    const statement = page.getByRole("region", { name: "Income statement" });
    await expect(statement).toBeVisible();
    const position = () => statement.evaluate(node => {
      const table = node.querySelector("table")!;
      const head = table.tHead!.getBoundingClientRect();
      const body = table.tBodies[0].getBoundingClientRect();
      const rail = node.closest(".mx-reading-container")!.querySelector(".mx-section-rail")!;
      return { headTop: head.top, headBottom: head.bottom, tableTop: table.getBoundingClientRect().top, bodyBottom: body.bottom,
        railBottom: rail.getBoundingClientRect().bottom,
        verticalOverflow: node.scrollHeight - node.clientHeight, horizontalOverflow: node.scrollWidth - node.clientWidth };
    });
    const before = await position();
    expect(before.verticalOverflow).toBeLessThanOrEqual(1);
    expect(before.horizontalOverflow).toBeGreaterThan(0);
    await statement.evaluate(node => {
      node.scrollLeft = 50;
      window.scrollBy(0, node.getBoundingClientRect().top + 140);
    });
    await expect.poll(async () => {
      const { headTop, headBottom, tableTop, bodyBottom, railBottom } = await position();
      return Math.abs(headTop - railBottom) < 2 && headTop > tableTop && headBottom < bodyBottom;
    }).toBe(true);
  });

  test("an A4 PDF includes every printed statement reading", async ({ page, browserName }) => {
    requirePdfTextExtraction(browserName);
    await page.goto("/research?ticker=NVDA&view=fundamentals");
    const statement = page.getByRole("table", { name: "Income statement" });
    await expect(statement.getByRole("rowheader", { name: "Diluted weighted shares" })).toBeVisible();
    const matrices = page.getByRole("table", { name: /^(Income statement|Balance sheet|Cash flow statement)$/ });
    await expect(matrices).toHaveCount(3);
    const compact = (text: string) => text.replace(/\s+/g, " ").trim();
    const rows = await matrices.locator("tbody tr").evaluateAll(nodes => nodes.map(node => ({
      label: node.querySelector("th")!.textContent!,
      values: [...node.querySelectorAll("button")].map(button => button.textContent!),
    })));
    const printed = await readA4PdfText(page, "nvda-financial-statements.pdf");
    const dividendChart = printed.split("Dividends per share")[1]?.split("Ex-dividend records")[0];
    expect(dividendChart).toMatch(/\b2016\b[\s\S]*\b2025\b/);
    const lines = printed.split("\n").map(compact);
    for (const row of rows) {
      const expected = compact([row.label, ...row.values].join(" "));
      expect.soft(lines, row.label).toContain(expected);
    }
  });

  test("a compact Analyst panel prints each forecast once in an A4 PDF", async ({ page, browserName }) => {
    requirePdfTextExtraction(browserName);
    await page.route("**/api/backend/research/NVDA/lens/analyst?**", async route => {
      const response = await route.fetch();
      const snapshot = await response.json();
      const quarter = { period: "0q", currency: "USD", numberOfAnalysts: 13 };
      await route.fulfill({ response, json: { ...snapshot, analyst: {
        ...snapshot.analyst,
        earningsEstimate: [{ ...quarter, avg: 17.43, low: 16.02, high: 18.11, yearAgoEps: 15.1 }],
        revenueEstimate: [{ ...quarter, avg: 271.9e9, low: 269e9, high: 275e9, yearAgoRevenue: 260e9 }],
      } } });
    });
    await page.goto("/research?ticker=NVDA&view=analyst");
    const panel = page.locator(".mx-panel").filter({ has: page.getByRole("heading", { name: "Earnings & revenue estimates" }) });
    const averageValues = panel.locator(".tm-table-compact dt").filter({ hasText: /^Average$/ }).locator("xpath=following-sibling::dd");
    await expect(averageValues).toHaveText(["US$17.43", "US$271.9bn"]);
    const printed = await readA4PdfText(page, "nvda-analyst-estimates.pdf");
    for (const value of await averageValues.allTextContents()) {
      expect.soft(printed.split(value).length - 1, value).toBe(1);
    }
  });

  test("reverse keyboard traversal clears the pinned statement label after panning", async ({ page, browserName }) => {
    test.skip(browserName !== "chromium", "Narrow table with desktop keyboard navigation");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/research?ticker=NVDA&view=fundamentals");
    const statement = page.getByRole("region", { name: "Income statement" });
    const start = statement.getByRole("button", { name: /^Gross margin · FY2026/ });
    await start.focus();
    const readings = statement.locator("tbody button");
    const startIndex = await start.evaluate(node =>
      [...node.closest("tbody")!.querySelectorAll("button")].indexOf(node as HTMLButtonElement));
    await statement.evaluate(node => { node.scrollLeft = node.scrollWidth; });
    const remaining = new Set(["FY2025", "FY2026"]);
    for (let index = startIndex - 1; index >= 0 && remaining.size; index--) {
      await page.keyboard.press("Shift+Tab");
      const target = readings.nth(index);
      await expect(target).toBeFocused();
      const year = (await target.getAttribute("aria-label"))?.match(/^Gross profit · (FY20(?:25|26)) ·/)?.[1];
      if (!year) continue;
      remaining.delete(year);
      await expect.poll(() => target.evaluate(node => {
        const focus = node.getBoundingClientRect();
        const label = node.closest("tr")!.querySelector("th")!.getBoundingClientRect();
        const region = node.closest("[data-slot=table-container]")!.getBoundingClientRect();
        return focus.left >= label.right - 1 && focus.right <= region.right + 1;
      })).toBe(true);
    }
    expect([...remaining]).toEqual([]);
  });

  test("operating facts use the latest covered basis and filings have dated link names", async ({ page }) => {
    await page.route("**/api/backend/research/NVDA/lens/overview?**", async (route) => {
      const response = await route.fetch();
      const overview = await response.json();
      const fundamentals = await route.fetch({
        url: route.request().url().replace("/overview?", "/fundamentals?"),
      });
      const { financialFacts } = await fundamentals.json();
      await route.fulfill({ response, json: { ...overview, financialFacts, researchEvidence: {
        ...overview.researchEvidence,
        filings: [
          { date: "2025-06-11", form: "8-K", title: "Current report", url: "https://example.com/filing-a" },
          { date: "2025-06-03", form: "8-K", title: "Current report", url: "https://example.com/filing-b" },
        ],
      } } });
    });
    await page.goto("/research?ticker=NVDA&view=overview");
    const facts = page.locator(".mx-bento-cell").filter({ has: page.getByRole("heading", { name: "Operating facts" }) });
    await expect(facts).toContainText("TTM · Q2 FY2027 · USD");
    await expect(facts.getByRole("button")).toHaveCount(4);
    const filings = page.locator(".mx-document-feed");
    await expect(filings.getByRole("link", { name: /8-K.*11 Jun/ })).toHaveAttribute("href", "https://example.com/filing-a");
    await expect(filings.getByRole("link", { name: /8-K.*3 Jun/ })).toHaveAttribute("href", "https://example.com/filing-b");
    await facts.getByRole("button", { name: /^Revenue/ }).press("Enter");
    await expect(page).toHaveURL(/frequency=ttm.*period=ttm%3A2026-07-31.*fact=revenue/);
    const detail = page.getByRole("dialog", { name: "Revenue" });
    await expect(detail).toContainText("TTM · Q2 FY2027");
    await detail.getByRole("button", { name: "Open complete statement" }).click();
    await expect(detail).toBeHidden();
    await expect(page.locator("#research-full")).toContainText("All reported rows");
  });

  test("operating facts with no covered period link to financial statements", async ({ page }) => {
    await page.route("**/api/backend/research/NVDA/lens/overview?**", async (route) => {
      const response = await route.fetch();
      const overview = await response.json();
      await route.fulfill({ response, json: { ...overview, financialFacts: {
        ...overview.financialFacts,
        observations: [],
      } } });
    });
    await page.goto("/research?ticker=NVDA&view=overview");
    await expect(page.getByText("Operating facts unavailable", { exact: true })).toBeVisible();
    await page.getByRole("link", { name: "View financials" }).click();
    await expect(page.getByRole("heading", { name: "Operating analysis" })).toBeVisible();
  });

  test("the overview accepts financial facts without a periods field", async ({ page }) => {
    await page.route("**/api/backend/research/NVDA/lens/overview?**", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: {
        ...await response.json(),
        financialFacts: { version: "synthetic", currency: "USD" },
      } });
    });
    await page.goto("/research?ticker=NVDA&view=overview");
    await expect(page.getByText("Operating facts unavailable", { exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: "View financials" })).toBeVisible();
  });

  test("a public company preview offers no unavailable financials link", async ({ page }) => {
    await page.route("**/api/backend/research/shell*", async (route) => {
      const response = await route.fetch();
      const shell = await response.json();
      shell.instruments = shell.instruments.filter((item: { ticker: string }) => item.ticker !== "NVDA");
      await route.fulfill({ response, json: shell });
    });
    await page.route("**/api/backend/securities/search?**", (route) => route.fulfill({ json: {
      query: "NVDA", results: [{ ticker: "NVDA", name: "NVIDIA Corporation", exchange: "NASDAQ", securityType: "EQUITY" }],
    } }));
    await page.route("**/api/backend/research/NVDA/lens/overview?**", async (route) => {
      const url = new URL(route.request().url());
      expect(url.searchParams.get("preview")).toBe("true");
      url.searchParams.delete("preview");
      const response = await route.fetch({ url: url.href });
      await route.fulfill({ response, json: { ...await response.json(), financialFacts: null } });
    });
    await page.goto("/research?ticker=NVDA&view=overview");
    await expect(page.getByRole("tab", { name: /Financials/ })).toHaveCount(0);
    await expect(page.getByText("Operating facts unavailable", { exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: "View financials" })).toHaveCount(0);
  });

  test("opening a statement reading with the keyboard returns focus when dismissed", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=fundamentals");
    const metric = page.getByRole("region", { name: "Income statement" }).getByRole("button", { name: /^Revenue ·/ }).first();
    await metric.press("Space");
    const detail = page.getByRole("dialog", { name: "Revenue" });
    await expect(detail).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(detail).toBeHidden();
    await expect(metric).toBeFocused();
  });

  test("the dividend plot waits for approach and the ex-dividend records remain accessible", async ({ page, isMobile }) => {
    test.skip(!isMobile, "Narrow viewport with the dividend plot below the fold");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/research?ticker=NVDA&view=fundamentals");
    const chart = page.getByRole("group", { name: "Complete-year dividends per share" });
    const records = page.getByText("Ex-dividend records", { exact: true }).first();
    await expect(records).toBeAttached();
    const highlight = await records.evaluate(node => {
      const property = "-webkit-tap-highlight-color";
      return {
        disclosure: getComputedStyle(node.closest("summary")!).getPropertyValue(property),
        native: getComputedStyle(document.documentElement).getPropertyValue(property),
        button: getComputedStyle(document.querySelector("button")!).getPropertyValue(property),
      };
    });
    expect(highlight.disclosure).toBe(highlight.native);
    expect(highlight.disclosure).not.toBe(highlight.button);
    await expect(chart).toHaveCount(0);
    await records.scrollIntoViewIfNeeded();
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await records.press("Enter");
    await expect(page.getByRole("table", { name: "Ex-dividend records" })).toBeVisible();
  });

  test("single-page chart records retain the count in their accessible caption", async ({ page }) => {
    await page.goto("/research?ticker=AAPL&view=fundamentals");
    const chart = page.getByRole("group", { name: "Income bridge" });
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await chart.press("Home");
    await chart.press("ArrowRight");
    const reading = page.locator('[data-chart-reading="selected"]').filter({ hasText: "Cost of revenue" });
    await expect(reading).toContainText(/FY\d{4}/);
    await expect(reading).toContainText(/−\d/);
    await chart.press("Escape");
    await page.getByRole("button", { name: "Values by step" }).click();
    const table = page.getByRole("region", { name: "Income bridge" }).getByRole("table");
    await expect(table).toBeVisible();
    const rows = await table.locator("tbody tr").count();
    expect(rows).toBeGreaterThan(0);
    await expect(table).toHaveAccessibleName(new RegExp(String(rows) + " records?"));
    await expect(table.locator("caption")).toHaveClass("sr-only");
  });

  test("financial sections read as one page and load every reported row on approach", async ({ page, isMobile }) => {
    let full = 0;
    page.on("request", (request) => {
      if (/\/research\/AAPL\/lens\/fundamentals\?.*detail=full/.test(request.url())) full += 1;
    });
    await page.goto("/research?ticker=AAPL&view=fundamentals");
    const index = page.getByRole("navigation", { name: "On this page" });
    await expect(index.getByRole("link")).toHaveText([
      "Operating analysis", "Income", "Balance sheet", "Cash flow", "Segments", "Ownership & dividends", "All reported rows",
    ]);
    await expect(page.getByRole("region", { name: "Income statement" })).toBeAttached();
    await expect(page.getByRole("region", { name: "Balance sheet" })).toBeAttached();
    await expect(page.getByRole("region", { name: "Cash flow statement" })).toBeAttached();
    expect(full).toBe(0);
    if (isMobile) {
      await page.setViewportSize({ width: 390, height: 844 });
      const statement = page.getByRole("region", { name: "Income statement" });
      const table = statement.getByRole("table", { name: "Income statement" });
      const rowHeader = table.getByRole("rowheader").first();
      await expect(table.getByRole("columnheader").first()).toBeVisible();
      await expect(rowHeader).toHaveCSS("position", "sticky");
      await expect(statement).toHaveAttribute("tabindex", "0");
      const before = await rowHeader.evaluate((node) => node.getBoundingClientRect().left);
      await statement.evaluate((node) => { node.scrollLeft = 40; });
      await expect.poll(() => statement.evaluate((node) => node.scrollLeft)).toBeGreaterThan(0);
      expect(Math.abs(await rowHeader.evaluate((node) => node.getBoundingClientRect().left) - before)).toBeLessThan(2);
      await expect.poll(() => statement.evaluate((node) => getComputedStyle(node, "::before").opacity)).toBe("1");
      await statement.evaluate((node) => { node.scrollLeft = node.scrollWidth; });
      await expect.poll(() => statement.evaluate((node) => getComputedStyle(node, "::after").opacity)).toBe("0");
      await expect(page.getByRole("group", { name: "Income bridge" })).toHaveAttribute("data-tm-chart-ready", "true");
      const records = page.getByRole("button", { name: "Values by step" });
      await tapRecordsBottom(records);
      await expect(page.getByRole("region", { name: "Income bridge" }).getByRole("table")).toBeVisible();
      await records.press("Enter");
    }
    await index.getByRole("link", { name: "Segments" }).click();
    await expect(page.locator("#research-business h2").first()).toBeFocused();
    const segment = page.getByRole("region", { name: "Segment revenue details" }).getByRole("button").first();
    await segment.press("Enter");
    await expect(segment).toHaveAttribute("aria-pressed", "true");
    await expect(page).toHaveURL(/segmentView=trend.*segmentMembers=/);
    await segment.press("Space");
    await expect(segment).toHaveAttribute("aria-pressed", "false");
    await index.getByRole("link", { name: "All reported rows" }).click();
    await expect(page.locator("#research-full h2").first()).toBeFocused();
    await expect.poll(() => full).toBeGreaterThan(0);
    // A former mode link opens its section, with the shared reporting controls above.
    await page.goto("/research?ticker=AAPL&view=fundamentals&financialMode=cash&frequency=ttm");
    await expect(page.locator("#research-cash h2").first()).toBeFocused();
    await expect(index.getByRole("link", { name: "Cash flow" })).toHaveAttribute("aria-current", "location");
    await expect(page.getByRole("radiogroup", { name: "Reporting frequency" }).or(page.getByRole("group", { name: "Reporting frequency" })).first()).toBeAttached();
  });

  for (const language of ["en", "zh"] as const) for (const theme of ["light", "dark"] as const) {
    test(`a published earnings brief opens Financials & business ahead of its reporting controls · ${language} · ${theme}`, async ({ page }, info) => {
      await page.addInitScript((scheme) => localStorage.setItem("mantine-color-scheme-value", scheme), theme);
      await page.emulateMedia({ colorScheme: theme, reducedMotion: "reduce" });
      await page.addInitScript((value) => localStorage.setItem("trading_max-locale", value), language);
      await page.route("**/api/backend/profile", async (route) => {
        const response = await route.fetch();
        await route.fulfill({ response, json: { ...await response.json(), assistantEnabled: true } });
      });
      await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: { ready: true, code: null } }));
      await page.route("**/api/backend/assistant/roles/earnings-brief/reading", (route) => route.fulfill({
        contentType: "application/x-ndjson",
        body: JSON.stringify({ type: "result", reading: {
          role: "earnings-brief", snapshotId: "synthetic", version: "synthetic", asOf: "2026-10-05T20:00:00Z",
          lines: [
            ["每股收益为 USD 1.90，预期为 1.80。", "EPS was USD 1.90 versus an estimate of 1.80.", "financials"],
            ["下季度每股收益一致预期为 USD 2.00。", "Consensus EPS for the next quarter was USD 2.00.", "analysts"],
          ].map(([zh, en, source]) => ({ zh, en, evidence: { source, tool: "research_earnings", evidenceId: "ev_brief",
            arguments: { ticker: "AAPL", fiscalPeriod: "FY2026 Q4", reportDate: "2026-10-01" } } })),
        } }) + "\n",
      }));
      await page.goto("/research?ticker=AAPL&view=fundamentals");
      await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", theme);
      const brief = page.locator(".mx-earnings-brief");
      await expect(brief).toContainText("AAPL · FY2026 Q4");
      await expect(page.locator("#research-performance")).toBeAttached();
      const order = await page.locator(".mx-reading-sections").evaluate((column) => [...column.children].slice(0, 3).map((child) =>
        child.classList.contains("mx-earnings-brief") ? "brief"
          : child.classList.contains("mx-research-context-toolbar") ? "controls" : child.id));
      expect(order).toEqual(["brief", "controls", "research-performance"]);
      const folder = process.env.ASSISTANT_SCREENSHOTS;
      if (folder) await page.screenshot({ scale: "css", path: join(folder, [info.project.name, language, theme, "financials-statements"].join("-") + ".png") });
    });
  }
});

test.describe("research section index", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");

  test("a wide index floats over the reading until the reader pins it", async ({ page, isMobile }) => {
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.goto("/research?ticker=AAPL&view=technical");
    const index = page.getByRole("navigation", { name: "On this page" });
    const toggle = page.getByRole("button", { name: "Sections on this page" });
    const pin = page.getByRole("button", { name: "Pin sections" });
    const reading = page.locator(".mx-reading-sections");
    if (isMobile) {
      // Phones keep the index as the sticky strip.
      await expect(index.getByRole("link", { name: "Seasonality" })).toBeVisible();
      await expect(toggle).toBeHidden();
      const outlineBox = (await index.boundingBox())!;
      expect((await reading.boundingBox())!.y).toBeGreaterThanOrEqual(outlineBox.y + outlineBox.height);
      return;
    }
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(index).toBeHidden();
    await expect(pin).toHaveCount(0);
    const width = (await reading.boundingBox())!.width;
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    // Floating: the outline uses the shared popover surface and keeps the same reading width.
    await expect(pin).toHaveAttribute("aria-pressed", "false");
    expect((await reading.boundingBox())!.width).toBe(width);
    await expect(page.locator(".mx-section-panel")).toHaveCSS("border-radius", "22px");
    await expect(index).toHaveCSS("opacity", "1");
    await expect(index.getByRole("link", { name: "Seasonality" })).toHaveCSS("opacity", "1");
    const surface = page.locator(".mx-section-panel");
    expect(await surface.evaluate((node) => getComputedStyle(node).backgroundColor))
      .toMatch(/^rgb\(/);
    await index.getByRole("link", { name: "Seasonality" }).click();
    await expect(page.locator("#research-seasonality h2").first()).toBeFocused();
    await expect(index.getByRole("link", { name: "Seasonality" })).toHaveAttribute("aria-current", "location");
    // The floating index works from the keyboard too, and marks one place at a time.
    await index.getByRole("link", { name: "Technical diagnosis" }).press("Enter");
    await expect(page.locator("#research-data h2").first()).toBeFocused();
    await expect(index.getByRole("link", { name: "Technical diagnosis" })).toHaveAttribute("aria-current", "location");
    await expect(index.locator('[aria-current="location"]')).toHaveCount(1);
    // Pinned: the index takes its own column and the reading narrows.
    await pin.click();
    await expect(pin).toHaveAttribute("aria-pressed", "true");
    await expect.poll(async () => (await reading.boundingBox())!.width).toBeLessThan(width);
    await index.getByRole("link", { name: "Price" }).click();
    await expect(page.locator("#research-price h2").first()).toBeFocused();
    await expect(index.getByRole("link", { name: "Price" })).toHaveAttribute("aria-current", "location");
    await expect(index.locator('[aria-current="location"]')).toHaveCount(1);
    await page.reload();
    await expect(pin).toHaveAttribute("aria-pressed", "true");
    await expect(index.getByRole("link", { name: "Seasonality" })).toBeVisible();
    await pin.click();
    await expect.poll(async () => (await reading.boundingBox())!.width).toBe(width);
  });
});

test("opening MaxAI at 1440 keeps all 12 seasonality months on one row", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");
  test.skip(isMobile, "Desktop MaxAI sidebar layout");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/research?ticker=NVDA&view=technical&technicalView=seasonality");
  const calendar = page.locator(".mx-month-calendar");
  const cells = calendar.locator(".mx-month-cell");
  await expect(cells).toHaveCount(12);

  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel).toBeVisible();
  const mainBox = (await page.locator("#main-content").boundingBox())!;
  const panelBox = (await panel.boundingBox())!;
  expect(mainBox.x + mainBox.width).toBeLessThanOrEqual(panelBox.x + 1);

  const rowMetrics = await calendar.evaluate((el) => {
    const tops = [...el.querySelectorAll(".mx-month-cell")].map((cell) => Math.round(cell.getBoundingClientRect().top));
    return {
      spread: Math.max(...tops) - Math.min(...tops),
      columnGap: getComputedStyle(el).columnGap,
    };
  });
  expect(rowMetrics.spread).toBeLessThanOrEqual(1);
  expect(rowMetrics.columnGap).toBe("4px");

  // Restored viewport breakpoints still wrap cleanly at <= 1100px (6 cols, 8px gap) and <= 767px (4 cols).
  await page.setViewportSize({ width: 1100, height: 900 });
  await expect.poll(() =>
    calendar.evaluate((el) => {
      const rows = new Set([...el.querySelectorAll(".mx-month-cell")].map((cell) => Math.round(cell.getBoundingClientRect().top)));
      return { rows: rows.size, columnGap: getComputedStyle(el).columnGap };
    }),
  ).toEqual({ rows: 2, columnGap: "8px" });

  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(() =>
    calendar.evaluate((el) => new Set([...el.querySelectorAll(".mx-month-cell")].map((cell) => Math.round(cell.getBoundingClientRect().top))).size),
  ).toBe(3);
});
