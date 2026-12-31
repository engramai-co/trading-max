import { expect, test, type Locator, type Page } from "@playwright/test";
import type { DashboardLens } from "../lib/types";
import { backendFixture } from "../tests/loading/fixtures";

test.skip(!process.env.PLAYWRIGHT_BASE_URL?.startsWith("http://127.0.0.1:"), "Requires the seeded local preview.");

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    if (!localStorage.getItem("trading_max-locale")) localStorage.setItem("trading_max-locale", "en");
  });
});

async function enlargeText(page: Page) {
  await page.addStyleTag({ content: ":root { font-size: 200% !important }" });
  await page.evaluate(() => document.fonts.ready.then(() => true));
}

async function expectInsidePage(target: Locator) {
  await expect(target).toBeVisible();
  await expect.poll(() => target.evaluate((el) => {
    const bounds = el.getBoundingClientRect();
    return bounds.left >= 0 && bounds.right <= document.documentElement.clientWidth + 1;
  })).toBe(true);
}

async function expectNoPageOverflow(page: Page) {
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth))
    .toBeLessThanOrEqual(1);
}

async function expectSingleLine(target: Locator) {
  await expect(target).toBeVisible();
  await expect.poll(() => target.evaluate((el) => {
    const range = document.createRange();
    range.selectNodeContents(el);
    return new Set([...range.getClientRects()].map(rect => Math.round(rect.top))).size;
  })).toBe(1);
}

test("phone dock labels and Overview readings reflow with the root text size", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  const lead = page.locator(".mx-overview-lead");
  const readings = lead.locator(".mx-overview-lead-label, .mx-overview-lead-figure > strong, .mx-overview-lead-figure > span");
  await expect(readings.first()).toBeVisible();
  const sizes = () => readings.evaluateAll(els => els.map(el => parseFloat(getComputedStyle(el).fontSize)));
  const original = await sizes();
  await enlargeText(page);
  const dock = page.getByRole("navigation", { name: "Quick navigation" });
  const links = dock.locator(".mx-mobile-dock-link");
  await expect(links).toHaveCount(6);
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    const labelsFit = await links.evaluateAll((items) => items.every(item => {
      const label = item.lastElementChild!;
      const text = document.createRange();
      text.selectNodeContents(label);
      const cell = item.getBoundingClientRect();
      return [...text.getClientRects()].every(rect => rect.left >= cell.left && rect.right <= cell.right);
    }));
    expect(labelsFit, `dock labels fit at ${width}px`).toBe(true);
    const amount = lead.locator(".mx-overview-lead-figure > strong > span").first();
    await expectInsidePage(amount);
    const rowPositions = await links.evaluateAll(items => items.map(item => item.getBoundingClientRect().top));
    expect(rowPositions.filter(top => top === rowPositions[0])).toHaveLength(3);
    await expect.poll(() => dock.evaluate(el => {
      const content = document.querySelector(".mx-content")!;
      return parseFloat(getComputedStyle(content).paddingBottom) >= el.getBoundingClientRect().height;
    })).toBe(true);
    if (width === 390) {
      const enlarged = await sizes();
      original.forEach((size, index) => expect(Math.abs(enlarged[index] - size * 2)).toBeLessThanOrEqual(2));
    }
  }
});

test("Overview keeps holding readings labelled when the phone columns wrap", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 844 });
  await page.goto("/");
  const group = page.locator(".mx-overview-holdings .mx-ledger-phone-group").first();
  const headings = group.locator(".mx-ledger-list-head");
  const row = group.locator(".mx-ledger-item dl").first();
  await expect(headings).toBeVisible();
  const columns = () => row.evaluate(el => new Set([...el.children].map(cell => cell.getBoundingClientRect().left)).size);
  await expect.poll(columns).toBe(4);
  await enlargeText(page);
  await expect(headings).toBeHidden();
  await expect.poll(columns).toBe(2);
  await expect(row.locator("dt").nth(1)).toHaveCSS("position", "static");
  await expectNoPageOverflow(page);
});

for (const { label, path, selector, indexFamily } of [
  { label: "ETF index family", indexFamily: "nasdaq-100", path: "/research?ticker=EQGB.L&view=tracking", selector: 'a.mx-text-link:has-text("Nasdaq 100")' },
  { label: "Review account summary", path: "/review?account=A", selector: ".mx-review-money dd.mx-up" },
  { label: "Settings index connection", path: "/settings?tab=accounts", selector: 'button:has-text("Connect EODHD")' },
  { label: "Settings model assignments", path: "/settings?tab=models", selector: 'button:has-text("Save model assignments")' },
  { label: "Settings schedule", path: "/settings?tab=automation", selector: 'a:has-text("See the schedule and update history")' },
]) {
  test(`${label} fits at 200% text on a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    if (indexFamily) {
      await page.route("**/api/backend/research/EQGB.L/fund?detail=tracking*", (route) => route.fulfill({ json: {
        ticker: "EQGB.L", state: "available", fetchedAt: "2026-11-11T12:00:00Z",
        benchmarkRelationship: { relation: "unconfirmed", comparisonId: indexFamily, benchmarkId: "nasdaq-100-nr" },
      } }));
    }
    await page.goto(path);
    await expect(page.locator(selector)).toBeVisible();
    await enlargeText(page);
    await expectInsidePage(page.locator(selector));
    await expectNoPageOverflow(page);
    if (path.startsWith("/settings")) {
      await page.setViewportSize({ width: 320, height: 844 });
      await expectInsidePage(page.locator(selector));
      await expectNoPageOverflow(page);
    }
  });
}

test("the drawdown heading fits between the Returns grids at 320px and 200% text", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 844 });
  await page.goto("/analytics?view=returns");
  const heading = page.locator(".mx-plot > [data-chart-heading]");
  await expect(heading).toHaveText("Period drawdown");
  const position = () => heading.evaluate((el: HTMLElement) => ({
    top: el.offsetTop,
    bottom: el.offsetTop + el.offsetHeight,
    fontSize: parseFloat(getComputedStyle(el).fontSize),
  }));
  expect(await position()).toEqual({ top: 264, bottom: 280, fontSize: 12 });
  await enlargeText(page);
  await expectInsidePage(heading);
  await expectSingleLine(heading);
  const enlarged = await position();
  expect(enlarged.fontSize).toBe(24);
  expect(enlarged.top).toBeGreaterThan(242);
  expect(enlarged.bottom).toBe(280);
});

test("Research section switcher fits at 200% text", async ({ page, isMobile }) => {
  test.skip(isMobile, "A desktop reading width exercises the floating switcher.");
  await page.goto("/research?ticker=NVDA&view=technical");
  const toggle = page.getByRole("button", { name: "Sections on this page" });
  await expect(toggle).toBeVisible();
  await enlargeText(page);
  await expectInsidePage(toggle);
  await expectNoPageOverflow(page);
  await toggle.click();
  await expect(page.getByRole("navigation", { name: "On this page" })).toBeVisible();
});

test("holding drawer keeps the £28,832.10 purchase cost on one line at 200% text", async ({ page, isMobile }) => {
  test.skip(isMobile, "Exercises the fixed-width desktop drawer.");
  await page.route("**/api/backend/dashboard/lens/holdings-positions*", (route) => {
    const lens = backendFixture(new URL(route.request().url())) as DashboardLens;
    const holding = lens.holdings![0];
    return route.fulfill({ json: {
      ...lens,
      holdings: [{ ...holding, costGbp: 28_832.10, currentPrice: 150, priceCurrency: "GBP" }],
    } });
  });
  await page.goto("/holdings");
  await page.locator(".mx-table-button:visible").first().click();
  const drawer = page.getByRole("dialog").filter({ has: page.locator(".mx-position-detail") });
  const amount = drawer.locator(".mx-position-summary .mx-metric").filter({ hasText: "Total purchase cost" })
    .locator(".mx-number-value");
  await expect(amount).toHaveText("£28,832.10");
  await enlargeText(page);
  await expectSingleLine(amount);
  await expect.poll(() => amount.evaluate(el => {
    const drawer = el.closest('[role="dialog"]')!.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(el);
    const text = range.getBoundingClientRect();
    return text.width > 0 && text.left >= drawer.left - 1 && text.right <= drawer.right + 1
      && text.top >= drawer.top - 1 && text.bottom <= drawer.bottom + 1;
  })).toBe(true);
});

test("Review highlights keep the signed amount together at 320px", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "zh"));
  await page.setViewportSize({ width: 320, height: 700 });
  await page.goto("/review?account=A");
  const loss = process.env.CI_PREVIEW ? "£14,511.20" : "£15,926.46";
  const amount = page.locator(".mx-review-highlights-panel .mx-highlight-figure > .mx-down")
    .filter({ hasText: loss });
  await expect(amount).toHaveText("−" + loss);
  await expectSingleLine(amount);
  await expectNoPageOverflow(page);
  await enlargeText(page);
  await expectInsidePage(amount);
  await expectSingleLine(amount);
  await expectNoPageOverflow(page);
});

test("valuation scenario percentages stay intact at 200% text", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/research?ticker=NVDA&view=valuation");
  const scenarios = page.getByRole("group", { name: "Select a valuation scenario" });
  const amounts = scenarios.locator("button > span").filter({ hasText: /%/ });
  await expect(amounts).toHaveCount(3);
  await enlargeText(page);
  for (const result of await amounts.all()) await expectSingleLine(result);
});

test("reduced motion shortens the sticky title fade and makes the border immediate", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.goto("/holdings");
  const title = page.locator(".mx-topbar-title strong");
  await expect(title).toHaveCSS("transition-duration", "0.12s");
  await expect(page.locator(".mx-topbar")).toHaveCSS("transition-duration", "0s");
});

test("the account popup lives in the workspace landmark and returns focus on Escape", async ({ page }) => {
  await page.goto("/");
  const trigger = page.getByRole("combobox", { name: "Portfolio account" });
  await trigger.press("Enter");
  const list = page.getByRole("listbox", { name: "Portfolio account" });
  await expect(list).toBeVisible();
  await expect(page.getByRole("main").getByRole("listbox")).toBeVisible();
  await page.keyboard.press("ArrowDown");
  await expect(list.getByRole("option").filter({ visible: true }).and(page.locator(":focus"))).toHaveCount(1);
  await page.keyboard.press("Escape");
  await expect(list).toBeHidden();
  await expect(trigger).toBeFocused();
});

test("phone shell and range menus retain their landmark and Escape behaviour", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/analytics?view=returns");
  for (const name of [/^More periods/, /^More$/]) {
    const trigger = page.getByRole("button", { name });
    await trigger.press("Enter");
    await expect(page.getByRole("main").getByRole("menu")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menu")).toBeHidden();
    await expect(trigger).toBeFocused();
  }
});

test.describe("390px touch viewport at 200% text", () => {
  test.use({ isMobile: true, hasTouch: true, viewport: { width: 390, height: 844 } });

  for (const { path, label, name } of [
    { path: "/", label: "More", name: /^More$/ },
    { path: "/analytics", label: "More periods", name: /^More periods/ },
  ]) {
    test(`all six dock links stay in the phone viewport with ${label} open`, async ({ page }) => {
      await page.goto(path);
      await enlargeText(page);
      await page.getByRole("button", { name }).tap();
      const menu = page.getByRole("menu");
      await expect(menu).toBeVisible();
      const links = page.getByRole("navigation", { name: "Quick navigation" }).getByRole("link");
      await expect(links).toHaveCount(6);
      const fit = () => links.evaluateAll(items => items.map(item => {
        const bounds = item.getBoundingClientRect();
        return bounds.width > 0 && bounds.left >= -1 && bounds.right <= 391;
      }));
      await expect.poll(fit).toEqual(Array(6).fill(true));

      await page.addStyleTag({ content: ".mx-mobile-dock { inset-inline-end: -120px; }" });
      await expect(menu).toBeVisible();
      await expect.poll(fit).toEqual(Array(6).fill(true));
    });
  }

  test("Help drawer clears the enlarged dock and keeps the keyboard inset", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/");
    await enlargeText(page);
    await page.getByRole("button", { name: "Period net P&L explained" }).first().press("Enter");
    const drawer = page.getByRole("dialog", { name: "Period net P&L" });
    await expect(drawer).toBeVisible();
    const bottom = () => drawer.evaluate(el => el.getBoundingClientRect().bottom);
    const dockTop = await page.locator(".mx-mobile-dock").evaluate(el => el.getBoundingClientRect().top);
    await expect.poll(bottom).toBeLessThanOrEqual(dockTop + 1);

    const keyboardTop = await page.evaluate(() => {
      const viewport = window.visualViewport!;
      const height = window.innerHeight - 220;
      Object.defineProperty(viewport, "height", { configurable: true, get: () => height });
      Object.defineProperty(viewport, "offsetTop", { configurable: true, get: () => 0 });
      viewport.dispatchEvent(new Event("resize"));
      return height;
    });
    await expect.poll(bottom).toBeLessThanOrEqual(keyboardTop + 1);
  });
});

test("range shortcut tooltip stays in the workspace landmark", async ({ page, isMobile }) => {
  test.skip(isMobile, "Keyboard shortcut tooltips are a desktop surface.");
  await page.goto("/analytics?view=returns");
  const button = page.getByRole("group", { name: "Performance range" }).getByRole("button", { name: "3M", exact: true });
  await button.focus();
  await expect(page.getByRole("main").getByRole("tooltip")).toBeVisible();
});
