import { expect, test, type Locator, type Page } from "@playwright/test";

test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires the seeded synthetic preview.");

test.beforeEach(async ({ page, isMobile }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
});

async function open(page: Page, path: string, locale = "en") {
  await page.addInitScript((language) => localStorage.setItem("trading_max-locale", language), locale);
  await page.goto(path);
}

test("keyboard explores Returns before activating a named panel", async ({ page, browserName }) => {
  await open(page, "/analytics?view=returns");
  const tabs = page.getByRole("tablist", { name: "Performance perspective" });
  const selected = tabs.getByRole("tab", { name: "Return comparison", selected: true });
  const risk = tabs.getByRole("tab", { name: "Risk profile" });
  const panel = page.getByRole("tabpanel", { name: "Return comparison" });
  await expect(selected).toHaveAttribute("aria-controls", (await panel.getAttribute("id"))!);
  if (browserName === "chromium") {
    await page.emulateMedia({ forcedColors: "active" });
    const underline = await selected.locator(".mx-tab-label").evaluate((label) =>
      getComputedStyle(label, "::after").borderBlockEndWidth);
    expect(underline).toBe("2px");
  }
  const historyLength = await page.evaluate(() => history.length);
  await selected.press("End");
  await expect(risk).toBeFocused();
  await expect(page).toHaveURL(/view=returns/);
  await expect(panel).toBeVisible();
  await page.keyboard.press("Enter");
  const riskPanel = page.getByRole("tabpanel", { name: "Risk profile" });
  await expect(riskPanel).toBeVisible();
  const riskBody = riskPanel.locator(":scope > .mx-data-body");
  await expect(riskBody).toHaveCSS("animation-name", "mx-fade");
  await expect(riskBody).toHaveCSS("animation-duration", "0.16s");
  await expect(riskBody).toHaveCSS("animation-timing-function", "ease");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await expect(riskBody).toHaveCSS("animation-name", "none");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(risk).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/view=risk/);
  expect(await page.evaluate(() => history.length)).toBe(historyLength);
  await tabs.getByRole("tab", { name: "Return comparison" }).click();
  await expect(selected).toBeVisible();
  const returnedChart = panel.locator(".mx-performance-chart");
  await expect(returnedChart).toHaveCSS("animation-name", "mx-fade");
  await expect(returnedChart).toHaveCSS("animation-duration", "0.16s");
});

test("shortcut keycaps retain a four-pixel radius with large text", async ({ page, isMobile }) => {
  test.skip(isMobile, "Keyboard shortcuts are shown on desktop.");
  await open(page, "/analytics?view=returns");
  await page.addStyleTag({ content: ":root { font-size: 20px; }" });
  const range = page.getByRole("group", { name: "Performance range", exact: true }).getByRole("button").first();
  await range.hover();
  const keycap = page.getByRole("tooltip").locator("kbd");
  await expect(keycap).toHaveCSS("border-top-left-radius", "4px");
});

async function stylesAtFractionalPhoneWidth(target: Locator, properties: string[]) {
  return target.evaluate(async (element, names) => {
    // The test browsers round iframe viewports to whole pixels. Double pixel-based media
    // widths and the fixture viewport to evaluate the same 767.5px boundary in CSS.
    const frame = document.createElement("iframe");
    frame.style.cssText = "position:fixed;left:-2000px;width:1535px;height:600px;border:0";
    document.body.append(frame);
    try {
      const fixture = frame.contentDocument!;
      const viewport = frame.contentWindow!;
      const css = Array.from(document.styleSheets, sheet =>
        Array.from(sheet.cssRules, rule => rule.cssText).join("\n")).join("\n");
      const style = fixture.createElement("style");
      style.textContent = css.replace(/@media[^{}]+/g, query => query.replace(
        /((?:max-width|width)\s*[:<>=]+\s*)(\d+(?:\.\d+)?)px/g,
        (_, feature: string, value: string) => feature + Number(value) * 2 + "px",
      ));
      fixture.head.append(style);
      fixture.body.append(element.cloneNode(true));
      // WebKit can report innerWidth as 0 until parent/frame layout settles on an initial animation frame.
      for (let attempt = 0; attempt < 20 && viewport.innerWidth !== 1535; attempt += 1) {
        frame.getBoundingClientRect();
        if (viewport.innerWidth === 1535) break;
        await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
      }
      if (viewport.innerWidth !== 1535) throw new Error(`Unexpected fixture width ${viewport.innerWidth}`);
      const computed = viewport.getComputedStyle(fixture.body.firstElementChild!);
      return names.map(name => computed.getPropertyValue(name));
    } finally {
      frame.remove();
    }
  }, properties);
}

test("Returns empty cells fill the fractional phone width", async ({ page }) => {
  await open(page, "/analytics?view=returns");
  await page.getByRole("button", { name: "Periodic returns (TWR)" }).click();
  const cell = page.locator(".mx-heat-empty").first();
  await expect(cell).toBeVisible();
  expect(await stylesAtFractionalPhoneWidth(cell, ["display", "min-height"])).toEqual(["grid", "44px"]);
});

test("Money placeholders keep compact margins at a fractional phone width", async ({ page }) => {
  await page.route("**/api/backend/dashboard/history?**", () => {});
  await open(page, "/analytics?view=money");
  const placeholder = page.locator(".mx-money-summary .mx-reading-placeholder").nth(1);
  await expect(placeholder).toBeVisible();
  expect(await stylesAtFractionalPhoneWidth(placeholder, ["margin-block-start", "margin-block-end"])).toEqual(["2px", "2px"]);
});

test("phone Returns ranges stay reachable through More", async ({ page, isMobile }) => {
  test.skip(!isMobile, "Phone range disclosure.");
  await open(page, "/analytics?range=3M");
  const ranges = page.getByRole("group", { name: "Performance range", exact: true });
  const more = page.getByRole("button", { name: "More periods", exact: true });
  await expect(ranges.getByRole("button")).toHaveCount(3);
  await more.press("Enter");
  const menu = page.getByRole("menu", { name: "More periods", exact: true });
  await expect(menu.getByRole("menuitem")).toHaveCount(5);
  await page.keyboard.press("Escape");
  await expect(menu).not.toBeVisible();
  await expect(more).toBeFocused();
  await more.click();
  await menu.getByRole("menuitem", { name: "1D", exact: true }).click();
  await expect(page.getByRole("button", { name: "More periods · 1D" })).toBeVisible();
  await expect(page).toHaveURL(/range=1D/);
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
});

test("Holdings exposes named panels at both levels", async ({ page }) => {
  await open(page, "/holdings");
  const views = page.getByRole("tablist", { name: "Holdings view" });
  const through = views.getByRole("tab", { name: "Look-through", exact: true });
  const directPanel = page.getByRole("tabpanel", { name: "Direct holdings", exact: true });
  await expect(directPanel).toBeVisible();
  await through.click();
  const throughPanel = page.getByRole("tabpanel", { name: "Look-through", exact: true });
  await expect(throughPanel).toBeVisible();
  const dimensions = throughPanel.getByRole("tablist", { name: "Exposure dimension" });
  const dimension = dimensions.getByRole("tab", { selected: true });
  await expect(dimension).toHaveAttribute("aria-controls", /.+/);
  const nested = throughPanel.getByRole("tabpanel");
  await expect(nested).toHaveAttribute("aria-labelledby", (await dimension.getAttribute("id"))!);
});

test("Settings keeps the active panel while keyboard focus moves", async ({ page }) => {
  await open(page, "/settings?tab=preferences");
  const tabs = page.getByRole("tablist", { name: "Settings sections" });
  const selected = tabs.getByRole("tab", { name: "Preferences", exact: true });
  const automation = tabs.getByRole("tab", { name: "Update schedule", exact: true });
  await selected.press("ArrowLeft");
  await expect(automation).toBeFocused();
  await expect(page.getByRole("tabpanel", { name: "Preferences", exact: true })).toBeVisible();
  await expect(page).toHaveURL(/tab=preferences/);
  await page.keyboard.press("Space");
  const schedule = page.getByRole("tabpanel", { name: "Update schedule", exact: true });
  await expect(schedule).toBeVisible();
  await expect(page).toHaveURL(/tab=automation/);
  await page.keyboard.press("Tab");
  await expect(schedule).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(automation).toBeFocused();

  const models = tabs.getByRole("tab", { name: "Model connections", exact: true });
  await page.keyboard.press("ArrowLeft");
  await page.keyboard.press("ArrowLeft");
  await expect(models).toBeFocused();
  await expect(schedule).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("tabpanel", { name: "Model connections", exact: true })).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const relationships = await tabs.getByRole("tab").evaluateAll((items) => items.map((tab) => {
    const panel = document.getElementById(tab.getAttribute("aria-controls") ?? "");
    return panel?.getAttribute("aria-labelledby") === tab.id;
  }));
  expect(relationships).toEqual([true, true, true, true, true]);
});

test("the Chinese exposure tabs fit at 390 pixels", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page, "/holdings?view=lookthrough", "zh");
  const tabs = page.getByRole("tablist", { name: "穿透维度" });
  await expect(tabs.getByRole("tab", { name: "来源与覆盖" })).toBeVisible();
  await expect.poll(() => tabs.evaluate((list) => list.scrollWidth - list.clientWidth)).toBeLessThanOrEqual(1);
});

test("sliding indicators animate through mid-flight reselections and snap in reduced motion", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await open(page, "/settings?tab=accounts");
  const tabs = page.getByRole("tablist", { name: "Settings sections" });
  await expect(tabs.locator("> .mx-indicator")).toBeVisible();
  await page.evaluate(() => document.fonts.ready);

  const result = await tabs.evaluate(async (list) => {
    const items = [...list.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    const indicator = list.querySelector<HTMLElement>(":scope > .mx-indicator")!;
    const nextFrame = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    const select = (tab: HTMLButtonElement) => new Promise<Animation[]>((resolve, reject) => {
      const observer = new MutationObserver(() => {
        if (tab.getAttribute("aria-selected") !== "true") return;
        observer.disconnect();
        const animations = indicator.getAnimations();
        if (animations.some(animation => animation.playState !== "running")) {
          reject(new Error("The selection indicator must be running before it is paused"));
          return;
        }
        animations.forEach(animation => animation.pause());
        resolve(animations);
      });
      observer.observe(tab, { attributes: true, attributeFilter: ["aria-selected"] });
      tab.click();
    });

    // Let the initial ResizeObserver notification run before the first selection.
    await nextFrame();
    const initial = indicator.getBoundingClientRect();
    const first = await select(items[4]);
    if (first.length !== 1 || !(first[0].effect instanceof KeyframeEffect)) {
      throw new Error(`Expected one initial indicator animation, found ${first.length}`);
    }
    // Seek the real animation to a fixed point in its flight. Waiting a frame alone can
    // sample time zero or a completed animation, depending on the browser's frame timing.
    first[0].currentTime = Number(first[0].effect.getComputedTiming().duration) / 4;
    await nextFrame();
    await nextFrame();
    const firstSurvivedResize = indicator.getAnimations().includes(first[0]);
    const midflight = indicator.getBoundingClientRect();

    const second = await select(items[3]);
    if (second.length !== 1) {
      throw new Error(`Expected one reselected indicator animation, found ${second.length}`);
    }
    second[0].currentTime = 0;
    const resumed = indicator.getBoundingClientRect();
    second[0].play();
    await second[0].finished;

    const settled = indicator.getBoundingClientRect();
    const target = items[3].getBoundingClientRect();
    return {
      firstSurvivedResize,
      travelled: Math.hypot(midflight.left - initial.left, midflight.top - initial.top),
      continued: Math.hypot(resumed.left - midflight.left, resumed.top - midflight.top),
      continuedWidth: Math.abs(resumed.width - midflight.width),
      remaining: Math.hypot(settled.left - resumed.left, settled.top - resumed.top),
      leftDiff: Math.abs(settled.left - target.left),
      topDiff: Math.abs(settled.top - target.top),
      widthDiff: Math.abs(settled.width - target.width),
    };
  });

  expect(result.firstSurvivedResize).toBe(true);
  expect(result.travelled).toBeGreaterThan(1);
  expect(result.continued).toBeLessThan(1);
  expect(result.continuedWidth).toBeLessThan(1);
  expect(result.remaining).toBeGreaterThan(1);
  expect(result.leftDiff).toBeLessThan(1);
  expect(result.topDiff).toBeLessThan(1);
  expect(result.widthDiff).toBeLessThan(1);

  await page.emulateMedia({ reducedMotion: "reduce" });
  const accounts = tabs.getByRole("tab", { name: "Accounts & data", exact: true });
  await accounts.click();
  await expect(accounts).toHaveAttribute("aria-selected", "true");
  const reduced = await tabs.evaluate((list) => {
    const indicator = list.querySelector<HTMLElement>(":scope > .mx-indicator")!;
    const active = list.querySelector<HTMLElement>('[aria-selected="true"]')!;
    const a = active.getBoundingClientRect();
    const b = indicator.getBoundingClientRect();
    return {
      animations: indicator.getAnimations().length,
      leftDiff: Math.abs(a.left - b.left),
      widthDiff: Math.abs(a.width - b.width),
    };
  });
  expect(reduced.animations).toBe(0);
  expect(reduced.leftDiff).toBeLessThan(1);
  expect(reduced.widthDiff).toBeLessThan(1);
});
