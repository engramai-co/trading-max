import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { largePositions, openLookThrough as open, positions } from "./look-through-fixtures";

test.describe("look-through companies", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");

  test("narrow panels mount 25 cards and preserve them in print", async ({ page, isMobile }) => {
    test.skip(isMobile, "A narrow panel in a wide window");
    await page.setViewportSize({ width: 1440, height: 900 });
    await open(page);
    const wide = page.getByRole("region", { name: "Underlying holdings", exact: true });
    const panel = page.getByRole("tablist", { name: "Exposure dimension" }).locator("xpath=ancestor::section[contains(@class, 'mx-panel')][1]");
    await expect(wide.getByRole("row")).toHaveCount(61);
    await panel.evaluate(node => { node.style.inlineSize = "458px"; });
    const results = page.locator(".mx-holdings-active");
    await expect(results).toHaveClass(/mx-mobile-holdings/);
    await expect(results.getByRole("button", { name: /SYN/ })).toHaveCount(25);
    await expect(wide).toHaveCount(0);
    await page.emulateMedia({ media: "print" });
    await expect(results).toHaveClass(/mx-mobile-holdings/);
    await page.emulateMedia({ media: "screen" });
    await panel.evaluate(node => { node.style.inlineSize = ""; });
    await expect(wide.getByRole("row")).toHaveCount(61);
  });

  test("phones lead with the companies and fold country, sector and ownership under one counted control", async ({ page, isMobile }) => {
    test.skip(!isMobile, "The phone layout");
    await open(page);
    const first = page.getByRole("button", { name: /SYN01/ });
    const dock = page.getByRole("navigation", { name: "Quick navigation", exact: true });
    expect((await first.boundingBox())!.y).toBeLessThan((await dock.boundingBox())!.y);
    const above = page.getByRole("navigation", { name: "Underlying holding pages, above the list", exact: true });
    const below = page.getByRole("navigation", { name: "Underlying holding pages, below the list", exact: true });
    await expect(above).toBeVisible();
    await expect(below).toHaveCount(1);
    const country = page.getByRole("combobox", { name: "Filter country", exact: true });
    const toggle = page.getByRole("button", { name: /^Filters/ });
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(country).toBeHidden();
    await expect(above.getByRole("button", { name: "First page", exact: true })).toBeDisabled();
    const next = above.getByRole("button", { name: "Next page", exact: true });
    await next.focus();
    await expect(next).toHaveCSS("outline-width", "2px");
    await next.press("Space");
    await expect(next).toBeFocused();
    await expect(above).toContainText("2 / 3");
    await above.getByRole("button", { name: "Last page", exact: true }).click();
    await expect(next).toBeDisabled();
    await below.getByRole("button", { name: "First page", exact: true }).press("Enter");
    await expect(above).toContainText("1 / 3");
    await expect(page.getByRole("group", { name: "Underlying holding pages", exact: true })).toBeFocused();
    await expect(page.getByRole("status").filter({ hasText: "Page 1 of 3" })).toHaveCount(1);
    await next.click();
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await country.click();
    await page.getByRole("option", { name: "United States", exact: true }).click();
    await expect(above).toContainText("1 / 2");
    await expect(page.getByRole("button", { name: "Filters (1 active)", exact: true })).toBeVisible();
    await expect(page.getByRole("status").filter({ hasText: "40 / 60" })).toBeVisible();
    expect((await page.getByRole("button", { name: "Clear filters", exact: true }).boundingBox())!.height).toBeGreaterThanOrEqual(44);
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
    await toggle.click();
    await expect(country).toBeHidden();
    await expect(page.getByRole("status").filter({ hasText: "40 / 60" })).toBeVisible();
    await page.getByRole("button", { name: "Clear filters", exact: true }).focus();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("button", { name: "Filters", exact: true })).toBeFocused();
    await expect(page.getByRole("button", { name: "Clear filters", exact: true })).toHaveCount(0);
    await expect(above).toContainText("1 / 3");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  });

  test("new snapshots leave the company drawer and its filter in place", async ({ page, isMobile }) => {
    await page.clock.install();
    const state = { runId: "synthetic-first", brokerAsOf: "2026-11-04T15:00:00Z" };
    await open(page, "en", state);
    if (isMobile) await page.getByRole("button", { name: /^Filters/ }).click();
    const country = page.getByRole("combobox", { name: "Filter country" });
    await country.click();
    await page.getByRole("option", { name: "United Kingdom", exact: true }).click();
    await page.getByRole("button", { name: /SYN01/ }).first().click();
    const drawer = page.getByRole("dialog", { name: "Underlying exposure" });
    await expect(drawer).toContainText("Synthetic Holding 1");

    state.runId = "synthetic-second";
    state.brokerAsOf = "2026-11-04T15:10:00Z";
    const refreshed = page.waitForResponse((response) =>
      response.url().includes("/dashboard/lens/holdings-lookthrough") && response.ok());
    await page.clock.fastForward(60_000);
    await refreshed;
    await expect(drawer).toContainText("Synthetic Holding 1");
    await page.keyboard.press("Escape");
    await expect(country).toHaveValue("United Kingdom");
    await expect(page).toHaveURL(/holdings\?view=lookthrough$/);
  });

  test("the phone filter count follows the root font size at label scale", async ({ page, isMobile }) => {
    test.skip(!isMobile, "The phone filter control");
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page);
    const filters = page.getByRole("button", { name: /^Filters/ });
    await filters.click();
    await page.getByRole("combobox", { name: "Filter country", exact: true }).click();
    await page.getByRole("option", { name: "United States", exact: true }).click();
    const count = filters.locator(".mx-exposure-filter-count");
    await expect(count).toHaveText("1");
    for (const [size, font, line] of [[12, "9px", "13.5px"], [20, "15px", "22.5px"]] as const) {
      await page.evaluate(size => { document.documentElement.style.fontSize = size + "px"; }, size);
      await expect(count).toHaveCSS("font-size", font);
      await expect(count).toHaveCSS("line-height", line);
    }

    await page.setViewportSize({ width: 320, height: 844 });
    await page.evaluate(() => { document.documentElement.style.fontSize = "200%"; });
    await expect(count).toHaveCSS("font-size", "24px");
    expect(await count.evaluate(el => {
      const range = document.createRange();
      range.selectNodeContents(el);
      const number = range.getBoundingClientRect();
      const badge = el.getBoundingClientRect();
      return number.height > 0 && number.top >= badge.top - 1 && number.bottom <= badge.bottom + 1;
    })).toBe(true);
    await page.getByRole("button", { name: "Clear filters" }).press("Enter");
    await expect(filters).toBeFocused();
    await page.getByRole("button", { name: "Show all 60" }).press("Enter");
    const last = page.getByRole("button", { name: /SYN60/ });
    await last.press("Enter");
    await page.getByRole("button", { name: "Close underlying exposure" }).tap();
    await expect(last).toBeFocused();
  });

  test("the phone exposure sheet keeps its figure size at both root text scales", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page);
    await page.getByRole("button", { name: /SYN01/ }).first().press("Enter");

    const sheet = page.getByRole("dialog", { name: "Underlying exposure", exact: true });
    await expect(sheet).toBeVisible();
    const figure = sheet.locator(".mx-metric-large .mx-number");
    for (const size of ["100%", "125%"]) {
      await page.evaluate((rootSize) => { document.documentElement.style.fontSize = rootSize; }, size);
      await expect(figure).toHaveCSS("font-size", "46px");
    }
  });

  test("wider screens keep every filter inline", async ({ page, isMobile }) => {
    test.skip(isMobile, "The desktop layout");
    await open(page);
    await expect(page.getByRole("button", { name: /^Filters/ })).toHaveCount(0);
    await page.getByRole("combobox", { name: "Filter country", exact: true }).click();
    await page.getByRole("option", { name: "United Kingdom", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: "20 / 60" })).toBeVisible();
    await page.getByRole("button", { name: "Clear filters", exact: true }).press("Enter");
    await expect(page.getByRole("searchbox", { name: "Search underlying holdings" })).toBeFocused();
    await expect(page.getByRole("combobox", { name: "Filter country", exact: true })).toHaveValue("All countries");
    await expect(page.getByRole("button", { name: "Clear filters", exact: true })).toHaveCount(0);
  });

  test("exposure details reveal the full name and issuer dates keep their published precision", async ({ page }) => {
    const name = "Synthetic Taiwan Semiconductor Manufacturing Company and International Subsidiaries Limited";
    const dateOnly = "2026-10-31";
    const timestamp = "2026-10-31T15:00:00Z";
    await page.clock.setFixedTime(new Date("2026-11-28T17:00:00Z"));
    await open(page, "en", undefined, [{ ...positions[0], name }], [
      { ticker: "SYN1", issuer: "Synthetic issuer", asOf: dateOnly },
      { ticker: "SYN2", issuer: "Synthetic issuer", asOf: timestamp },
    ]);
    const row = page.getByRole("button", { name: /SYN01/ });
    await row.press("Enter");
    const detail = page.getByRole("dialog", { name: "Underlying exposure" });
    const instrument = detail.getByText(name, { exact: true });
    await expect(instrument).toHaveCSS("white-space", "normal");
    await expect(instrument).toHaveCSS("max-width", "none");
    await page.keyboard.press("Escape");
    await expect(row).toBeFocused();

    await page.getByRole("tab", { name: "Sources & coverage" }).click();
    const basis = page.getByRole("button", { name: "Invested asset coverage · Coverage basis", exact: true });
    await expect(basis).toHaveCount(1);
    await expect(page.getByText("GICS eligible asset coverage", { exact: true })).toBeVisible();
    await basis.press("Enter");
    const disclosure = page.getByRole("dialog", { name: "Coverage basis", exact: true });
    for (const value of ["£45,000", "£50,000", "£32,000", "£40,000"]) {
      await expect(disclosure.getByText(value, { exact: true })).toBeVisible();
    }
    await page.keyboard.press("Escape");
    await expect(page.locator(`time[datetime="${dateOnly}"]`)).toHaveText("31 Oct");
    await expect(page.locator(`time[datetime="${timestamp}"]`)).toHaveText("31 Oct 15:00");
  });

  test("the exposure sheet requests and shows the quote basis only on touch", async ({ page, isMobile }) => {
    if (!isMobile) await page.clock.install();
    await open(page);
    const priceRequests: string[] = [];
    await page.route("**/api/backend/research/SYN01/prices*", (route) => {
      priceRequests.push(route.request().url());
      return route.fulfill({ json: {
        ticker: "SYN01",
        requestedInterval: "15m",
        actualInterval: "15m",
        currency: "USD",
        timezone: "America/New_York",
        points: [
          { date: "2026-11-03T16:00:00", close: 120 },
          { date: "2026-11-04T09:30:00", close: 122 },
          { date: "2026-11-04T10:00:00", close: 125 },
        ],
      } });
    });
    const holding = page.getByRole("button", { name: /SYN01/ }).first();
    if (isMobile) {
      await holding.tap();
    } else {
      await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1_000));
      await holding.press("Enter");
      await page.clock.runFor(1_000);
    }
    const drawer = page.getByRole("dialog", { name: "Underlying exposure" });
    await expect(drawer.getByText("Total exposure", { exact: true })).toBeVisible();
    if (!isMobile) {
      const close = drawer.getByRole("button", { name: "Close underlying exposure" });
      await expect(close).toBeFocused();
      await expect(drawer).not.toContainText(/Market quote|Market close|\+4\.17%/);
      await close.press("Escape");
      await page.clock.runFor(100);
      await expect(drawer).toHaveCount(0);
      await expect(holding).toBeFocused();
      expect(priceRequests).toHaveLength(0);
      await page.clock.resume();
      await expect(page.locator(".mx-peek")).toContainText("Market quote");
      expect(priceRequests).toHaveLength(1);
      return;
    }
    await expect(drawer).toContainText("Market quote");
    await expect(drawer).toContainText("US$125.00");
    await expect(drawer).toContainText("+4.17%");
    await expect(drawer.locator('time[datetime="2026-11-04T10:00:00"]')).toBeVisible();
    expect(priceRequests).toHaveLength(1);
  });
});

for (const { height, title } of [
  { height: 568, title: "the dock covers none of the controls" },
  { height: 667, title: "the first company starts above the dock" },
] as const) {
  test.describe("look-through companies on a 320 × " + height + " phone", () => {
    test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");
    test.use({ viewport: { width: 320, height } });

    for (const locale of ["zh", "en"] as const) {
      test(title + " (" + locale + ")", async ({ page, isMobile }) => {
        test.skip(!isMobile, "The phone layout");
        const zh = locale === "zh";
        await open(page, locale);
        const dock = (await page.getByRole("navigation", { name: zh ? "快捷导航" : "Quick navigation", exact: true }).boundingBox())!;
        if (height === 667) {
          expect((await page.getByRole("button", { name: /SYN01/ }).boundingBox())!.y).toBeLessThan(dock.y);
          return;
        }
        const sort = page.getByRole("combobox", { name: zh ? "敞口排序" : "Sort exposure", exact: true });
        const views = page.getByRole("group", { name: zh ? "公司视图" : "Company view", exact: true }).getByRole("button");
        await expect(views).toHaveText(zh ? ["排名", "组成"] : ["Rank", "Mix"], { useInnerText: true });
        const centre = async (control: typeof sort) => { const box = (await control.boundingBox())!; return box.y + box.height / 2; };
        expect(Math.abs((await centre(sort)) - (await centre(views.first())))).toBeLessThan(2);
        for (const control of [
          page.getByRole("searchbox", { name: zh ? "搜索底层持仓" : "Search underlying holdings", exact: true }),
          page.getByRole("button", { name: zh ? "筛选" : "Filters", exact: true }),
          sort,
          views.first(),
          views.last(),
        ]) {
          const box = (await control.boundingBox())!;
          expect(box.height).toBeGreaterThanOrEqual(44);
          expect(box.y + box.height).toBeLessThanOrEqual(dock.y);
        }
      });
    }
  });
}

test.describe("look-through 5,100 companies", () => {
  test.describe.configure({ mode: "default" });
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");

  test("Show all keeps every row available to Find, assistive technology and keyboard navigation", { tag: "@solo" }, async ({ page, isMobile, browserName }) => {
    test.setTimeout(120_000);
    await open(page, "en", undefined, largePositions);

    if (isMobile) {
      await expect(page.locator(".mx-mobile-holdings")).toHaveCount(1);
      await expect(page.locator(".mx-desktop-holdings")).toHaveCount(0);
    } else {
      await expect(page.locator(".mx-desktop-holdings")).toHaveCount(1);
      await expect(page.locator(".mx-mobile-holdings")).toHaveCount(0);
    }

    const pager = page.getByLabel(
      isMobile ? "Underlying holding pages, below the list" : "Underlying holding pages",
      { exact: true },
    );
    await expect(pager).toContainText(isMobile ? "1 / 204" : "1 / 51");

    const footer = page.locator(".mx-exposure-paging").last();
    const expand = footer.getByRole("button", { name: "Show all 5,100", exact: true });
    const collapse = footer.getByRole("button", { name: "Show in pages", exact: true });
    const rowLocator = isMobile
      ? page.locator("[data-company-records]:not([data-company-retired] *) .mx-holding-mobile")
      : page.locator("[data-company-records]:not([data-company-retired] *) tbody tr[data-company-key]");
    const firstButton = isMobile
      ? rowLocator.first().filter({ hasText: "L0001" })
      : rowLocator.first().getByRole("button", { name: /L0001/ });

    await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
    await expand.evaluate((button: HTMLButtonElement) => {
      button.focus({ preventScroll: true });
      button.click();
    });
    await expect(collapse).toBeFocused();
    await expect(pager).toHaveCount(0);

    await expect(rowLocator).toHaveCount(5100, { timeout: 45_000 });
    await page.evaluate(() => {
      if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
      window.scrollTo({ top: 0, behavior: "instant" });
    });
    await expect(firstButton).toBeInViewport();
    await expect(rowLocator.last()).not.toBeInViewport();

    if (browserName === "chromium") {
      const cdp = await page.context().newCDPSession(page);
      await cdp.send("Accessibility.enable");
      const { root } = await cdp.send("DOM.getDocument");
      const { nodeId } = await cdp.send("DOM.querySelector", {
        nodeId: root.nodeId,
        selector: isMobile ? '[data-company-key*="entity:large-5100"]' : '[data-company-key*="entity:large-5100"] button',
      });
      const { nodes } = await cdp.send("Accessibility.getPartialAXTree", { nodeId });
      expect(nodes).toEqual(expect.arrayContaining([
        expect.objectContaining({ ignored: false, role: { type: "role", value: "button" },
          name: expect.objectContaining({ value: expect.stringContaining("Alpha Holding 5100") }) }),
      ]));
      await cdp.send("Accessibility.disable");
      await cdp.detach();
    }

    const found = await page.evaluate(() => {
      const find = (window as Window & {
        find?: (text: string, caseSensitive: boolean, backwards: boolean, wrap: boolean) => boolean;
      }).find;
      window.getSelection()?.removeAllRanges();
      return find?.call(window, "Alpha Holding 5100", false, false, true);
    });
    expect(found).toBe(true);
    const lastRow = rowLocator.last();
    const lastButton = isMobile ? lastRow : lastRow.getByRole("button", { name: /L5100/ });
    await expect(lastButton).toBeInViewport();
    if (isMobile) await lastButton.tap();
    else await lastButton.click();
    const drawer = page.getByRole("dialog", { name: "Underlying exposure" });
    await expect(drawer).toContainText("Alpha Holding 5100");
    await page.keyboard.press("Escape");
    await expect(drawer).toHaveCount(0);

    await page.evaluate(() => window.scrollTo(0, 0));
    await expect(firstButton).toBeVisible();
    await expect(firstButton).toBeInViewport();
    const nextRow = rowLocator.nth(1);
    const nextButton = isMobile ? nextRow : nextRow.getByRole("button", { name: /L0002/ });
    await expect(nextButton).toBeVisible();
    await firstButton.focus();
    await page.keyboard.press(browserName === "webkit" ? "Alt+Tab" : "Tab");
    await expect(nextButton).toBeFocused();
  });

  test("expanded results preserve sorting, filtering and pagination", { tag: "@solo" }, async ({ page, isMobile }) => {
    const holdings = [...largePositions.slice(0, 259), largePositions[5099]];
    await open(page, "en", undefined, holdings);
    const footer = page.locator(".mx-exposure-paging").last();
    const expand = footer.getByRole("button", { name: "Show all 260", exact: true });
    const collapse = footer.getByRole("button", { name: "Show in pages", exact: true });
    const pager = page.getByLabel(
      isMobile ? "Underlying holding pages, below the list" : "Underlying holding pages",
      { exact: true },
    );
    const rowLocator = page.locator("[data-company-records]:not([data-company-retired] *) [data-company-key]");
    await expand.click();
    await expect(rowLocator).toHaveCount(260);
    const toolbar = page.locator(isMobile ? ".mx-exposure-toolbar" : ".mx-toolbar")
      .filter({ has: page.locator(".mx-search-input") });
    const sort = toolbar.getByRole("combobox", { name: "Sort exposure", exact: true });
    const options = page.locator('[data-slot="select-content"]');
    await sort.click();
    await options.getByRole("option", { name: "Name A–Z", exact: true }).click();
    await expect(rowLocator.first()).toContainText("Alpha Holding 5100");

    const search = toolbar.getByRole("searchbox", { name: "Search underlying holdings", exact: true });
    await search.fill("L0250");
    await expect(page.getByRole("status").filter({ hasText: "1 / 260" })).toBeVisible();
    await expect(rowLocator.first()).toContainText("L0250");
    await sort.click();
    await options.getByRole("option", { name: "Largest indirect", exact: true }).click();
    await expect(rowLocator).toHaveCount(1);
    await expect(rowLocator.first()).toContainText("L0250");

    await collapse.click();
    await page.mouse.move(0, 0);
    await expect(search).toHaveValue("L0250");
    await search.fill("");
    await expect(pager).toBeVisible();
    await expect(expand).toBeVisible();
    await expect(footer).toHaveCSS("opacity", "1");
    await expect(page.locator("[data-company-retired]")).toHaveCount(0, { timeout: 20_000 });
    await expect(page.locator('[data-slot="hover-card-content"]')).toHaveCount(0);
    await page.evaluate(() => Promise.all(
      document.getAnimations()
        .filter(animation => animation.effect?.getTiming().iterations !== Infinity)
        .map(animation => animation.finished.catch(() => undefined)),
    ));
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  });

  test("overlapping searches expose only rows and counts for the latest input", async ({ page }) => {
    test.setTimeout(60_000);
    const started = Date.now();
    const stage = (name: string) => console.log("timing", process.env.SEARCH_SCOPE, name, Date.now() - started);
    await open(page, "en", undefined, largePositions);
    const footer = page.locator(".mx-exposure-paging").last();
    await footer.getByRole("button", { name: "Show all 5,100", exact: true }).click();
    await expect(footer.getByRole("button", { name: "Show in pages", exact: true })).toBeVisible();
    const toolbar = page.locator(".mx-exposure-toolbar, .mx-exposure-filters");
    const search = toolbar.getByRole("searchbox", { name: "Search underlying holdings" });
    const count = page.locator("[data-company-count]");
    await search.fill("L0");
    await expect(count).toHaveText("999 / 5,100");
    await expect(count).toBeVisible();
    await expect(page.locator("[data-company-retired]")).toHaveCount(0, { timeout: 20_000 });

    stage("ready");
    const observation = await search.evaluateHandle((input: HTMLInputElement) => {
      const panel = input.closest('[role="tabpanel"]')!;
      const rows = () => panel.querySelector<HTMLElement>("[data-company-result]:not([data-company-retired])");
      const counter = panel.querySelector<HTMLElement>("[data-company-count]")!;
      const live = counter.parentElement!.querySelector('[role="status"]')!;
      const samples: Array<{
        source: string; search: string; ticker: string | null; count: string; announcement: string; covered: boolean;
      }> = [];
      function sample(source: string) {
        if (input.value !== "L4" && input.value !== "L2500") return;
        const active = rows();
        const covered = Boolean(active?.closest("[inert], [hidden]"));
        const first = active?.querySelector<HTMLElement>("[data-company-key]");
        samples.push({
          source,
          search: input.value,
          ticker: !covered && first ? first.textContent?.match(/L\d{4}/)?.[0] ?? null : null,
          count: getComputedStyle(counter).visibility === "visible" ? counter.textContent ?? "" : "",
          announcement: live.closest("[inert]") ? "" : live.textContent ?? "",
          covered,
        });
      }
      const inputEvent = () => sample("input");
      document.addEventListener("input", inputEvent);
      const mutations = new MutationObserver(() => sample("commit"));
      mutations.observe(panel, { childList: true, subtree: true, attributes: true, characterData: true,
        attributeFilter: ["inert", "data-company-retired", "data-company-filter-key"] });
      let frame: number;
      function measureFrame() {
        sample("frame");
        frame = requestAnimationFrame(measureFrame);
      }
      frame = requestAnimationFrame(measureFrame);
      return () => {
        document.removeEventListener("input", inputEvent);
        mutations.disconnect();
        cancelAnimationFrame(frame);
        return samples;
      };
    });

    let samples: Array<{
      source: string; search: string; ticker: string | null; count: string; announcement: string; covered: boolean;
    }>;
    try {
      stage("watching");
      const overlap = await search.evaluate((input: HTMLInputElement) => {
        const panel = input.closest('[role="tabpanel"]')!;
        const results = panel.querySelector<HTMLElement>("[data-company-filter-key]")!;
        const previousFilterKey = results.getAttribute("data-company-filter-key");
        const inertBeforeFirst = results.inert;
        const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
        const typeQuery = (value: string) => {
          setValue.call(input, value);
          input.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
        };
        input.focus({ preventScroll: true });
        typeQuery("L4");
        const beforeSecond = {
          inputValue: input.value,
          inert: results.inert,
          filterKey: results.getAttribute("data-company-filter-key"),
        };
        typeQuery("L2500");
        return { previousFilterKey, inertBeforeFirst, beforeSecond };
      });
      stage("typed");
      expect(overlap.inertBeforeFirst).toBe(false);
      expect(overlap.previousFilterKey).toBe(JSON.stringify(["l0", "all", "all", "all", "total"]));
      expect(overlap.beforeSecond).toEqual({
        inputValue: "L4",
        inert: true,
        filterKey: overlap.previousFilterKey,
      });
      const activeResult = page.locator("[data-company-result]:not([data-company-retired])");
      if (process.env.SEARCH_SCOPE !== "original") {
        await expect(count).toHaveText("1 / 5,100");
        stage("count-ready");
        await expect(page.locator("[data-company-retired]")).toHaveCount(0, { timeout: 20_000 });
        stage("retired");
      }
      await expect(activeResult.getByRole("button", { name: /L2500/ })).toBeVisible();
      stage("visible");
      await expect(count).toHaveText("1 / 5,100");
      stage("count");
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      stage("frame");
      samples = await observation.evaluate(stop => stop());
    } finally {
      await observation.dispose();
    }
    stage("samples");
    for (const query of ["L4", "L2500"]) {
      expect(samples).toContainEqual({ source: "input", search: query, ticker: null, count: "", announcement: "", covered: true });
    }
    const latest = { search: "L2500", ticker: "L2500", count: "1 / 5,100", covered: false };
    expect(samples).toContainEqual({ source: "commit", ...latest, announcement: "" });
    expect(samples).toContainEqual(expect.objectContaining({ source: "frame", ...latest }));
    expect(samples.filter(sample => sample.search === "L2500" && (
      sample.ticker !== null && sample.ticker !== "L2500" ||
      sample.count !== (sample.ticker === "L2500" ? "1 / 5,100" : "") ||
      sample.announcement !== "" && sample.announcement !== "1 / 5,100"
    ))).toEqual([]);
    await expect(count.locator("..").getByRole("status")).toHaveText("1 / 5,100");
    stage("done");
  });
});

test("a refreshed snapshot preserves focus beyond the first page of expanded holdings", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");
  await page.clock.install();
  const state = { runId: "synthetic-first", brokerAsOf: "2026-11-04T15:00:00Z" };
  const holdings = largePositions.slice(0, 260);
  await open(page, "en", state, holdings);

  await page.getByRole("button", { name: "Show all 260", exact: true }).click();
  const selector = isMobile ? ".mx-mobile-holdings .mx-holding-mobile" : ".mx-desktop-holdings tbody tr";
  const rows = page.locator(selector);
  await expect(rows).toHaveCount(260);
  const holding = page.getByRole("button", { name: /L0121/ });
  await expect(rows.nth(120)).toContainText("L0121");
  await holding.focus();
  await expect(holding).toBeFocused();

  holdings[120] = { ...holdings[120], name: "Refreshed Holding 121", valueGbp: 20000 };
  state.runId = "synthetic-second";
  state.brokerAsOf = "2026-11-04T15:10:00Z";
  await page.clock.fastForward(60_000);
  await expect(rows.first()).toContainText("Refreshed Holding 121");
  await expect(rows).toHaveCount(260);
  await expect(holding).toBeFocused();
  await holding.press("Enter");
  const drawer = page.getByRole("dialog", { name: "Underlying exposure" });
  await expect(drawer).toContainText("Refreshed Holding 121");
  await page.keyboard.press("Escape");
  await expect(holding).toBeFocused();
});

test("printing immediately after Show all includes every batch and reopening yields again", async ({ page, isMobile }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");
  await open(page, "en", undefined, largePositions.slice(0, 120));

  await page.evaluate(() => {
    Object.defineProperty(window, "scheduler", {
      configurable: true,
      value: { yield: () => new Promise(() => {}) },
    });
  });
  const expand = page.getByRole("button", { name: "Show all 120", exact: true });
  await expand.click();
  const selector = isMobile ? ".mx-mobile-holdings .mx-holding-mobile" : ".mx-desktop-holdings tbody tr";
  const counts = await page.evaluate((rows) => {
    const before = document.querySelectorAll(rows).length;
    window.dispatchEvent(new Event("beforeprint"));
    return { before, onPrint: document.querySelectorAll(rows).length };
  }, selector);
  const firstPageSize = isMobile ? 25 : 100;
  expect(counts).toEqual({ before: firstPageSize, onPrint: 120 });

  const screenViewport = page.viewportSize()!;
  await page.emulateMedia({ media: "print" });
  await page.setViewportSize({ ...screenViewport, width: isMobile ? 840 : 640 });
  const paper = await page.evaluate(() => ({
    printing: window.matchMedia("print").matches,
    narrow: window.matchMedia("(max-width: 767px)").matches,
  }));
  expect(paper).toEqual({ printing: true, narrow: !isMobile });
  const lastHolding = page.locator(selector).last();
  await expect(lastHolding).toContainText("L0120");
  await expect(lastHolding).toBeVisible();
  await page.setViewportSize(screenViewport);
  await page.emulateMedia({ media: "screen" });
  await page.evaluate(() => window.dispatchEvent(new Event("afterprint")));

  await page.getByRole("button", { name: "Show in pages", exact: true }).click();
  await expand.click();
  await expect(page.locator(selector)).toHaveCount(firstPageSize);
});
