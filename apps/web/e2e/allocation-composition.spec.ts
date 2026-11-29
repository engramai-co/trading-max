import { expect, test, type Page } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { readingLineClass, readingTitleClass } from "../workspace/assistant/reading-classes";

const countries = [
  { country: "United States", allocationPct: 0.70, valueGbp: 7000 },
  { country: "United Kingdom", allocationPct: 0.10, valueGbp: 1000 },
  ...Array.from({ length: 12 }, (_, i) => ({ country: `Region ${i + 1}`, allocationPct: 0.20 / 12, valueGbp: 2000 / 12 })),
];

test.describe("allocation composition", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");
  test.beforeEach(async ({ page }) => {
    // Hit-test the final ring geometry rather than its entrance animation.
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.route("**/api/backend/health", (route) => route.fulfill({ json: {
      service: "trading_max-api", status: "ok", latestRunId: null,
    } }));
    await page.route("**/api/company-logo/**", (route) => route.fulfill({ status: 204 }));
    await page.route("**/api/backend/dashboard/lens/holdings-lookthrough", (route) => route.fulfill({ json: {
      runId: "synthetic-allocation",
      lookthrough: {
        available: true, positions: [], sources: [], underlyingCount: 14,
        countryAllocation: countries,
        industryAllocation: [{ industry: "Technology", allocationPct: 0.8, valueGbp: 8000 }, { industry: "Consumer", allocationPct: 0.2, valueGbp: 2000 }],
        gicsSubIndustryAllocation: [],
        lookthroughCoveragePct: 1, gicsCoveragePct: 1, etfValueGbp: 10000,
      },
    } }));
    await page.goto("/holdings?view=lookthrough");
    await page.getByRole("tab", { name: "Countries", exact: true }).click();
    // Phones label the same choice "Mix".
    await page.getByRole("group", { name: "Allocation chart" }).getByRole("button", { name: /^(Composition|Mix)$/ }).click();
  });

  test("preserves the lead slice and one allocation table in both appearances", async ({ page }) => {
    const controls = page.getByRole("group", { name: "Allocation chart" });
    const leadKey = page.getByRole("button", { name: "United States 70.0%" }).locator("i");
    const table = page.getByRole("table", { name: "Complete allocation details" });
    await page.evaluate(() => {
      localStorage.setItem("mantine-color-scheme-value", "auto");
      window.dispatchEvent(new StorageEvent("storage", {
        key: "mantine-color-scheme-value",
        newValue: "auto",
        storageArea: localStorage,
      }));
    });
    for (const [colorScheme, colour] of [["light", "rgb(131, 149, 174)"], ["dark", "rgb(143, 163, 191)"]] as const) {
      await page.emulateMedia({ colorScheme });
      await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", colorScheme);
      await expect(leadKey).toHaveCSS("background-color", colour);
      const canvas = page.getByRole("group", { name: "Allocation composition", exact: true }).locator("canvas").first();
      await expect.poll(() => canvas.evaluate((node: HTMLCanvasElement) => {
        const swatch = getComputedStyle(document.documentElement).getPropertyValue("--allocation-2").trim();
        const [r, g, b] = swatch.slice(1).match(/../g)!.map((channel) => parseInt(channel, 16));
        const pixels = node.getContext("2d")!.getImageData(0, 0, node.width, node.height).data;
        let opaque = 0;
        for (let i = 0; i < pixels.length; i += 4) {
          if (pixels[i] === r && pixels[i + 1] === g && pixels[i + 2] === b && pixels[i + 3] === 255) opaque++;
        }
        return opaque;
      })).toBeGreaterThan(30);
      await controls.getByRole("button", { name: "Details", exact: true }).click();
      await expect(table).toBeVisible();
      await expect(page.locator(".mx-allocation-ranking__track")).toHaveCount(0);
      await controls.getByRole("button", { name: /^(Composition|Mix)$/ }).click();
    }
  });

  test("allocation plot geometry stays fixed with larger default text", async ({ page }) => {
    await page.addStyleTag({ content: "html { font-size: 20px !important; }" });
    const chart = page.getByRole("group", { name: "Allocation composition", exact: true });
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    const composition = page.locator(".mx-allocation-composition");
    await expect.poll(() => composition.evaluate((node) => ({
      plotHeight: getComputedStyle(node.querySelector(".mx-allocation-canvas")!).height,
      centerTop: getComputedStyle(node.querySelector(".mx-allocation-center")!).top,
      targetMinHeight: getComputedStyle(node.querySelector('.mx-allocation-choices [aria-pressed="true"]')!).minHeight,
    }))).toEqual({ plotHeight: "320px", centerTop: "160px", targetMinHeight: "44px" });
  });

  test("nested allocation readings retain detail typography at 125% text", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addStyleTag({ content: "html { font-size: 125% !important; }" });
    const details = page.locator(".mx-allocation-details");
    await details.evaluate((node, [titleClass, lineClass]) => {
      const reading = document.createElement("section");
      const title = document.createElement("h3");
      const paragraph = document.createElement("p");
      reading.className = "mx-inline-reading";
      title.className = titleClass;
      title.textContent = "Nested reading";
      paragraph.className = lineClass;
      paragraph.textContent = "Synthetic reading text";
      reading.append(title, paragraph);
      node.append(reading);
    }, [readingTitleClass, readingLineClass]);
    const reading = details.locator(".mx-inline-reading");
    await expect(reading.locator("h3")).toHaveCSS("font-size", "20px");
    await expect(reading.locator("h3")).toHaveCSS("margin-bottom", "20px");
    await expect(reading.locator("p")).toHaveCSS("margin", "0px");
  });

  test("hover keeps the selected allocation fill", async ({ page, isMobile }) => {
    test.skip(isMobile, "Exercises mouse hover.");
    const selected = page.getByRole("button", { name: "United States 70.0%" });
    const unselected = page.getByRole("button", { name: /United Kingdom/ });
    await page.mouse.move(0, 0);
    await expect(selected).toHaveAttribute("aria-pressed", "true");
    await expect(unselected).toHaveAttribute("aria-pressed", "false");
    const fill = await selected.evaluate((node) => getComputedStyle(node).backgroundColor);
    const unselectedFill = await unselected.evaluate((node) => getComputedStyle(node).backgroundColor);
    expect(fill).not.toBe(unselectedFill);
    await unselected.hover();
    await expect(unselected).not.toHaveCSS("background-color", unselectedFill);
    await selected.hover();
    await expect(selected).toHaveCSS("background-color", fill);
  });

  test("clicking or tapping a slice fixes accurate details, including small and grouped categories", async ({ page, isMobile }) => {
    const chart = page.getByRole("group", { name: "Allocation composition", exact: true });
    const details = page.getByRole("region", { name: "Selected category details" });
    const choices = page.getByRole("group", { name: "Choose allocation category" });
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await choices.getByRole("button", { name: "United Kingdom", exact: false }).click();
    await expect(details).toContainText("£1,000.00");
    await chart.scrollIntoViewIfNeeded();
    const box = (await chart.boundingBox())!;
    // The right-hand ring midpoint is within the 70% US slice. Selection
    // must originate from the chart itself, not merely the companion list.
    const x = box.x + box.width / 2 + Math.min(box.width, box.height) * 0.35;
    const y = box.y + box.height / 2;
    if (isMobile) await page.touchscreen.tap(x, y);
    else await page.mouse.click(x, y);
    await expect(details).toContainText("United States");
    await expect(details).toContainText("£7,000.00");
    await expect(details).toContainText("70.0%");
    // A click elsewhere on the page keeps the fixed selection.
    await page.getByRole("heading", { name: "Holdings", level: 1, exact: true }).click();
    await expect(details).toContainText("United States");
    await choices.getByRole("button", { name: "Other categories", exact: false }).click();
    await expect(details).toContainText("£333.33");
    await expect(details).toContainText("3.3%");
    await expect(details).toContainText("Region 11");
    await expect(details).toContainText("Region 12");
    await page.getByRole("tab", { name: "Sectors", exact: true }).click();
    await expect(details).toContainText("Technology");
    await expect(details).not.toContainText("United States");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  });

  test("keyboard navigation changes the persistent details and selection", async ({ page }) => {
    const chart = page.getByRole("group", { name: "Allocation composition", exact: true });
    const details = page.getByRole("region", { name: "Selected category details" });
    await chart.focus();
    await chart.press("ArrowRight");
    await expect(details).toContainText("United Kingdom");
    await chart.press("End");
    await expect(details).toContainText("Other categories");
    await chart.press("Home");
    await expect(details).toContainText("United States");
    await expect(page.getByRole("button", { name: "United States 70.0%" })).toHaveAttribute("aria-pressed", "true");
  });
});

test.describe("company composition", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires a local preview.");
  const alpha = { ticker: "ALPHA", name: "Alpha Corporation", country: "United States", valueGbp: 5000, allocationPct: 0.5, directValueGbp: 3000, indirectValueGbp: 2000 };
  const companies = (count: number, valueGbp: number) => Array.from({ length: count }, (_, i) => ({
    ticker: `CO${String(i + 1).padStart(2, "0")}`, name: `Synthetic Company ${i + 1}`,
    country: "United Kingdom", valueGbp, allocationPct: valueGbp / 10000,
    directValueGbp: 0, indirectValueGbp: valueGbp,
  }));
  const positions = [alpha, ...companies(40, 100)];
  // More companies than one 100-row page, still within the same invested value.
  const longTail = [alpha, ...companies(140, 25)];
  async function openCompanies(page: Page, rows: typeof positions) {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.route("**/api/backend/health", (route) => route.fulfill({ json: {
      service: "trading_max-api", status: "ok", latestRunId: null,
    } }));
    await page.route("**/api/company-logo/**", (route) => route.fulfill({ status: 204 }));
    await page.route("**/api/backend/dashboard/lens/holdings-lookthrough", (route) => route.fulfill({ json: {
      runId: "synthetic-companies", lookthrough: {
        available: true, positions: rows, underlyingCount: rows.length, sources: [],
        countryAllocation: countries, industryAllocation: [], gicsSubIndustryAllocation: [],
        investedValueGbp: 10000, nonSecurityValueGbp: 1000, cashValueGbp: 300,
        lookthroughCoveragePct: 0.9, gicsCoveragePct: 1, etfValueGbp: 6000,
      },
    } }));
    await page.goto("/holdings?view=lookthrough");
    await page.getByRole("group", { name: "Company view", exact: true }).getByRole("button", { name: /^(Composition|Mix)$/ }).click();
  }

  test("includes direct and fund exposure, the full tail and a separate uncovered slice", async ({ page, isMobile }) => {
    await openCompanies(page, positions);
    const chart = page.getByRole("group", { name: "Allocation composition", exact: true });
    const details = page.getByRole("region", { name: "Selected category details" });
    const choices = page.getByRole("group", { name: "Choose allocation category" });
    await expect(chart).toHaveAttribute("data-tm-chart-ready", "true");
    await expect(choices.getByRole("button")).toHaveCount(14);
    await expect(details).toContainText("Alpha Corporation");
    await expect(details).toContainText("£5,000.00");
    await expect(details).toContainText("£3,000.00");
    await expect(details).toContainText("£2,000.00");
    await expect(details).toContainText("50.0%");
    await choices.getByRole("button", { name: "Other companies", exact: false }).click();
    await expect(details).toContainText("£2,900.00");
    await expect(details).toContainText("29.0%");
    // A grouped slice must not add thousands of duplicate company rows to the DOM.
    await expect(details.locator("li")).toHaveCount(0);
    await choices.getByRole("button", { name: "Unresolved & other assets", exact: false }).click();
    await expect(details).toContainText("£1,000.00");
    await expect(details).toContainText("10.0%");
    await expect(details).not.toContainText("Direct");
    await chart.scrollIntoViewIfNeeded();
    const box = (await chart.boundingBox())!;
    const x = box.x + box.width / 2 + Math.min(box.width, box.height) * 0.35;
    const y = box.y + box.height / 2;
    if (isMobile) await page.touchscreen.tap(x, y);
    else await page.mouse.click(x, y);
    await expect(details).toContainText("Alpha Corporation");
    await chart.focus();
    await chart.press("ArrowRight");
    await expect(details).toContainText("Synthetic Company 1");
    await chart.press("Home");
    await expect(details).toContainText("Alpha Corporation");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
    if (process.env.ALLOCATION_CAPTURE_DIR) {
      if (!isMobile) {
        await page.getByRole("button", { name: "Choose appearance", exact: true }).click();
        await page.getByRole("menuitem", { name: "Dark", exact: true }).click();
      }
      await page.getByRole("heading", { name: "Holdings", level: 1, exact: true }).click();
      await (isMobile ? page.locator(".mx-allocation-composition") : page.getByRole("tablist", { name: "Exposure dimension", exact: true }))
        .evaluate((element) => element.scrollIntoView({ block: "start" }));
      await page.screenshot({ path: `${process.env.ALLOCATION_CAPTURE_DIR}/${isMobile ? "mobile" : "desktop"}.png` });
    }
  });

  test("keeps the complete paginated company table and leaves portfolio weights unchanged when filtering", async ({ page, isMobile }) => {
    await openCompanies(page, longTail);
    const details = page.getByRole("region", { name: "Selected category details" });
    const search = page.getByRole("searchbox", { name: "Search underlying holdings", exact: true });
    // Phones page above and below the list, and each pager names its place.
    const pages = page.getByLabel(isMobile ? "Underlying holding pages, below the list" : "Underlying holding pages", { exact: true });
    await expect(pages).toBeVisible();
    await expect(page.getByRole("button", { name: /Synthetic Company 140\b/ })).toHaveCount(0);
    // Showing all lifts paging over the same rows; paging returns on request.
    await page.getByRole("button", { name: "Show all 141", exact: true }).click();
    await expect(pages).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Synthetic Company 140\b/ })).toBeVisible();
    await page.getByRole("button", { name: "Show in pages", exact: true }).click();
    await expect(pages).toBeVisible();
    await search.fill("CO40");
    await expect(page.getByRole("button", { name: /Synthetic Company 40/ })).toBeVisible();
    await expect(page.getByRole("group", { name: "Company view", exact: true })
      .getByRole("button", { name: /Unfiltered portfolio/ })).toBeVisible();
    await expect(page.getByText("Composition across all investment accounts", { exact: true })).toHaveCount(0);
    await expect(details).toContainText("Alpha Corporation");
    await expect(details).toContainText("50.0%");
    await page.getByRole("group", { name: "Company view", exact: true }).getByRole("button", { name: "Rank", exact: true }).click();
    await expect(page.getByRole("group", { name: "Allocation composition", exact: true })).toHaveCount(0);
    await expect(search).toHaveValue("CO40");
  });
});
