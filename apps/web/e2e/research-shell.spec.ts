import { expect, test, type Page } from "@playwright/test";

const fundTicker = "GATED.L";
const fundInstrument = {
  ticker: fundTicker, name: "Synthetic London Fund", exchange: "LSE", isFund: true,
  held: false, watchlisted: true, order: 0, status: "ready", lastRunId: "synthetic",
  categoryId: "", exposureGbp: 0, directValueGbp: 0,
};

async function previewFund(page: Page, observation: (view: string, preview: boolean) => { price: number; asOf: string } | null) {
  let listed = false;
  await page.route("**/api/backend/research/shell*", (route) => route.fulfill({ json: {
    status: { runId: "synthetic", overall: "fresh", artifacts: [] },
    instruments: listed ? [fundInstrument] : [],
    watchlistCategories: [],
  } }));
  await page.route("**/api/backend/watchlist", (route) => {
    listed = true;
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/backend/securities/search?**", (route) => route.fulfill({ json: {
    query: fundTicker,
    results: [{ ticker: fundTicker, name: fundInstrument.name, exchange: "LSE", securityType: "ETF" }],
  } }));
  await page.route("**/api/backend/research/GATED.L/lens/*", (route) => {
    const url = new URL(route.request().url());
    const view = url.pathname.split("/").at(-1)!;
    const reading = observation(view, url.searchParams.get("preview") === "true");
    return route.fulfill({ json: {
      ticker: fundTicker, view, runId: "synthetic", generatedAt: "2026-11-12T18:00:00Z",
      context: {
        quote: { ticker: fundTicker, listing: "LSE:GATED", currency: "GBP", exchange: "LSE",
          price: reading?.price ?? null, asOf: reading?.asOf ?? null,
          schedule: { sessions: [
            { date: "2026-11-11", open: "2026-11-11T08:00:00Z", close: "2026-11-11T16:30:00Z" },
            { date: "2026-11-12", open: "2026-11-12T08:00:00Z", close: "2026-11-12T16:30:00Z" },
          ], until: "2026-11-13T08:00:00Z" },
        },
        assetType: "ETF", capabilities: [], datasets: [],
      },
    } });
  });
}

test.describe("research shell", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires the seeded preview.");

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.emulateMedia({ reducedMotion: "reduce" });
  });

  test("the ticker keeps its heading style through loading, error and retry", { tag: "@critical" }, async ({ page, isMobile }) => {
    const initial = Promise.withResolvers<void>();
    let recover = false;
    await page.route("**/api/backend/research/shell*", async (route) => {
      await initial.promise;
      return recover ? route.fulfill({ json: {
        status: { runId: "synthetic", overall: "fresh", artifacts: [] },
        instruments: [], watchlistCategories: [],
      } }) : route.fulfill({ status: 503 });
    });
    await page.route("**/api/backend/securities/search?**", (route) => route.fulfill({
      json: { query: fundTicker, results: [] },
    }));

    const ticker = page.getByRole("heading", { name: fundTicker, level: 2, exact: true });
    const expectTickerStyle = async () => {
      await expect(ticker).toBeVisible();
      const style = await ticker.evaluate((node) => {
        const heading = getComputedStyle(node);
        return {
          scale: parseFloat(heading.fontSize) / parseFloat(getComputedStyle(node.parentElement!).fontSize),
          weight: heading.fontWeight, margin: heading.margin,
        };
      });
      expect(style).toEqual({ scale: 1.5, weight: isMobile ? "600" : "700", margin: "0px" });
    };
    try {
      await page.goto(`/research?ticker=${fundTicker}`, { waitUntil: "domcontentloaded" });
      await expect(page.locator(".mx-loading-research")).toBeVisible();
      await expectTickerStyle();
    } finally {
      initial.resolve();
    }
    const retry = page.getByRole("button", { name: "Try again" });
    await expect(retry).toBeVisible();
    await expectTickerStyle();
    recover = true;
    await retry.click();
    await expect(page.getByText(`No results for “${fundTicker}”`, { exact: true })).toBeVisible();
    await expect(ticker).toHaveCount(0);
  });

  test("the current list destination is marked and stepping is scoped to its buttons", { tag: "@critical" }, async ({ page }) => {
    await page.goto("/research?ticker=NVDA");
    const tab = page.getByRole("tab", { name: "Overview" });
    const next = page.getByRole("button", { name: "Next", exact: true });
    const trigger = page.locator(".mx-security-switcher");
    await expect(next).toBeEnabled();
    await tab.press("j");
    await expect(page).toHaveURL(/ticker=NVDA/);
    await trigger.click();
    const list = page.getByRole("dialog", { name: "Research list", exact: true });
    const current = list.getByRole("list").getByRole("link", { name: /NVDA/ });
    await expect(current).toHaveAttribute("aria-current", "page");
    await expect(current).toHaveAttribute("href", /ticker=NVDA/);
    await page.keyboard.press("Escape");
    await expect(trigger).toBeFocused();
    await next.press("j");
    await expect(page).not.toHaveURL(/ticker=NVDA/);
    await expect(page.locator(".mx-security-meta > strong")).not.toHaveText("NVDA");
    await page.getByRole("button", { name: "Previous", exact: true }).press("k");
    await expect(page).toHaveURL(/ticker=NVDA/);
  });

  test("the pinned research list keeps fixed sticky spacing at 125% text", async ({ page, isMobile }) => {
    test.skip(isMobile, "Pinning is a wide-layout action.");
    await page.addInitScript(() => localStorage.setItem("mx-research-list-pinned", "true"));
    await page.goto("/research?ticker=NVDA&view=technical");
    await page.addStyleTag({ content: "html { font-size: 125% !important; }" });
    const pinned = page.getByRole("complementary", { name: "Research list" });
    await expect(pinned).toBeVisible();
    await expect.poll(() => pinned.evaluate((node) => {
      const style = getComputedStyle(node);
      return { position: style.position, top: style.top, padding: style.padding };
    })).toEqual({ position: "sticky", top: "20px", padding: "16px" });
    await expect(pinned.locator(".mx-watchlist")).toHaveCSS("scroll-padding-top", "4px");
  });

  test("a pinned list keeps its width and filters while switching the selected research", async ({ page, isMobile }) => {
    test.skip(isMobile, "Pinning is a wide-layout action.");
    await page.route("**/api/backend/profile", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), assistantVisible: true } });
    });
    await page.goto("/research?ticker=NVDA&view=technical");
    const trigger = page.locator(".mx-security-switcher");
    await trigger.click();
    const sheet = page.getByRole("dialog", { name: "Research list", exact: true });
    await sheet.getByRole("button", { name: "Pin research list" }).click();
    const pinned = page.getByRole("complementary", { name: "Research list" });
    const filter = pinned.getByRole("searchbox", { name: "Filter research list" });
    await trigger.press("Enter");
    await expect(page.locator('[role="dialog"]').filter({ hasText: "Research list" })).toHaveCount(0);
    await expect(filter).toBeFocused();
    await filter.fill("AAPL");
    await pinned.getByRole("link", { name: /AAPL/ }).click();
    await expect(page).toHaveURL(/ticker=AAPL.*view=technical/);
    await expect(filter).toHaveValue("AAPL");
    await expect(pinned.getByRole("link", { name: /AAPL/ })).toHaveAttribute("aria-current", "page");
    expect((await pinned.boundingBox())?.width).toBe(228);
    await page.getByRole("button", { name: /MaxAI/ }).first().click();
    expect((await pinned.boundingBox())?.width).toBe(228);
  });

  test("a failed new lens has its own retry state and keeps focus on its tab", { tag: "@critical" }, async ({ page }) => {
    let recover = false;
    await page.route("**/api/backend/research/NVDA/lens/analyst?**", (route) =>
      recover ? route.continue() : route.fulfill({ status: 503, json: { detail: "Synthetic interruption" } }),
    );
    await page.goto("/research?ticker=NVDA&view=fundamentals");
    const pane = page.getByRole("tabpanel");
    await expect(pane.getByRole("heading", { name: "Operating analysis" })).toBeAttached();
    const analyst = page.getByRole("tab", { name: "Estimates & events" });
    await analyst.press("Enter");
    await expect(analyst).toBeFocused();
    await expect(pane).toHaveAccessibleName("Estimates & events");
    await expect(pane.getByRole("heading", { name: "Operating analysis" })).toHaveCount(0);
    await expect(pane.getByText("Could not load “Estimates & events”")).toBeVisible();
    recover = true;
    await pane.getByRole("button", { name: "Try again" }).click();
    await expect(pane.getByRole("heading", { name: "Ratings & targets" }).first()).toBeVisible();
  });

  test("a long bilingual name and large header amounts stay within the phone", async ({ page }) => {
    const name = "Synthetic International Semiconductor Holdings " + "国家半导体设备技术发展有限公司".repeat(4);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/api/backend/research/shell*", async (route) => {
      const response = await route.fetch();
      const shell = await response.json();
      await route.fulfill({ response, json: {
        ...shell,
        instruments: shell.instruments.map((item: { ticker: string }) => item.ticker === "NVDA"
          ? { ...item, name, brokerPrice: null, directValueGbp: 1e45 } : item),
      } });
    });
    await page.route("**/api/backend/research/NVDA/lens/ledger?**", async (route) => {
      const response = await route.fetch();
      const lens = await response.json();
      await route.fulfill({ response, json: {
        ...lens,
        context: { ...lens.context, quote: {
          ...lens.context.quote, price: 1e45, change: -1e45, changePct: -1e45,
        } },
      } });
    });
    await page.goto("/research?ticker=NVDA&view=ledger");
    const header = page.locator(".mx-security-panel");
    await expect(header.getByRole("button", { name: name + ", open research list" })).toBeVisible();
    const quote = header.locator(".mx-security-amount");
    const position = header.getByText(/^Held £/);
    await expect(quote).toContainText("1,000,000,000");
    await expect(position).toBeVisible();
    const change = header.locator(".mx-security-change");
    await expect(change).toContainText(/−.*%.*\(−US\$1,000,000,000/);
    expect(await header.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await header.getByRole("button", { name: name + ", open research list" }).focus();
    for (const [reading, label] of [[position, "Holding value"], [quote, "Price"], [change, "Price change"]] as const) {
      await page.keyboard.press("Tab");
      await expect(reading).toBeFocused();
      await expect(reading).toHaveAttribute("tabindex", "0");
      await expect(reading).toHaveAccessibleName(label);
      const before = await reading.evaluate((element) => element.scrollLeft);
      await page.keyboard.press("ArrowRight");
      await expect.poll(() => reading.evaluate((element) => element.scrollLeft)).toBeGreaterThan(before);
    }
    await page.setViewportSize({ width: 1800, height: 900 });
    for (const reading of [position, quote, change]) {
      await expect(reading).not.toHaveAttribute("tabindex", "0");
    }
    await page.setViewportSize({ width: 390, height: 844 });
    for (const reading of [position, quote, change]) {
      await expect(reading).toHaveAttribute("tabindex", "0");
    }
  });

  test("a public ETF keeps the verified close across lenses and explains gated links", async ({ page }) => {
    await previewFund(page, (view) => view === "overview" ? { price: 513.6, asOf: "2026-11-12" } : null);
    await page.goto(`/research?ticker=${fundTicker}&view=tracking`);
    const quote = page.locator(".mx-security-price");
    await expect(quote).toContainText("£513.60");
    await expect(quote).toContainText(/12 Nov(?: 2026)? close/);
    await page.getByRole("tab", { name: "Peers" }).click();
    await expect(quote).toContainText("£513.60");
    await page.goto(`/research?ticker=${fundTicker}&view=options`);
    await expect(page).toHaveURL((url) => !url.searchParams.has("view"));
    await expect(page.getByText("Add to the research list to open “Options”.")).toBeVisible();
    await expect(page.getByRole("tab", { name: "Options" })).toHaveCount(0);
  });

  test("ETF tracking uses the fresher dated close from its Overview", async ({ page }) => {
    await previewFund(page, (view) => view === "overview" ? { price: 220, asOf: "2026-11-12" }
      : view === "technical" ? { price: 110, asOf: "2026-11-11" } : null);
    await page.goto(`/research?ticker=${fundTicker}&view=technical`);
    const quote = page.locator(".mx-security-price");
    await expect(quote).toContainText("£110.00");
    await page.getByRole("tab", { name: "Index & tracking" }).click();
    await expect(quote).toContainText("£220.00");
    await expect(quote).toContainText(/12 Nov(?: 2026)? close/);
  });

  test("ETF tracking ranks the same-session close at the exchange's scheduled close", async ({ page }) => {
    await previewFund(page, (view) => view === "overview" ? { price: 220, asOf: "2026-11-12" }
      : view === "technical" ? { price: 110, asOf: "2026-11-12T11:00:00Z" } : null);
    await page.goto(`/research?ticker=${fundTicker}&view=technical`);
    const quote = page.locator(".mx-security-price");
    await expect(quote).toContainText("£110.00");
    await page.getByRole("tab", { name: "Index & tracking" }).click();
    await expect(quote).toContainText("£220.00");
    await expect(quote).toContainText(/12 Nov(?: 2026)? close/);
  });

  test("an enrolled ETF clears a retained quote from its public preview", async ({ page }) => {
    await previewFund(page, (view, preview) =>
      view === "overview" && preview ? { price: 110, asOf: "2026-11-11" } : null);
    await page.goto(`/research?ticker=${fundTicker}`);
    const quote = page.locator(".mx-security-price");
    await expect(quote).toContainText("£110.00");
    await page.getByRole("button", { name: "Add to research list" }).click();
    await expect(page.getByRole("tab", { name: "Holdings & overlap" })).toBeVisible();
    await expect(quote).toContainText("Price unavailable");
    await expect(quote).not.toContainText("£110.00");
  });

  test("a public ETF analyst link explains that the perspective is unavailable", async ({ page }) => {
    await previewFund(page, () => null);
    await page.goto(`/research?ticker=${fundTicker}&view=analyst`);
    await expect(page).toHaveURL((url) => !url.searchParams.has("view"));
    await expect(page.getByText("This perspective is unavailable. Showing Overview.")).toBeVisible();
    await expect(page.getByText(/Add to the research list to open/)).toHaveCount(0);
  });
});
