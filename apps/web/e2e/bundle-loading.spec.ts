import { expect, test, type Response } from "@playwright/test";
import { desk, lens } from "./valuation-desk";

for (const presentation of ["web", "app"] as const) {
  test(`${presentation} search keeps the first keystrokes during a slow Research chunk`, async ({ page, isMobile }) => {
    const base = presentation === "app" ? process.env.DESKTOP_DEMO_QA_URL : process.env.PLAYWRIGHT_BASE_URL;
    test.skip(!base?.startsWith("http://127.0.0.1:"), "Requires a local synthetic preview.");
    test.skip(presentation === "app" && isMobile, "The App uses the desktop preview.");
    const path = (presentation === "app" ? "/desktop" : "") + "/research?ticker=SYNT";
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.emulateMedia({ reducedMotion: "reduce" });
    await desk(page);

    // Remember initial script responses so the later interception cannot pass if Valuation is eager.
    const initialScripts: Promise<string>[] = [];
    function rememberScript(response: Response) {
      if (response.request().resourceType() === "script" && new URL(response.url()).pathname.startsWith("/_next/static/chunks/")) {
        initialScripts.push(response.text());
      }
    }
    page.on("response", rememberScript);
    await page.goto(new URL(path, base).href);
    const perspectives = page.getByRole("tablist", { name: "Research perspectives" });
    const overview = perspectives.getByRole("tab", { name: "Overview" });
    await expect(overview).toHaveAttribute("aria-selected", "true");
    page.off("response", rememberScript);
    const hasValuation = (body: string) => body.includes('"Adjust assumptions"');
    const firstLoad = await Promise.all(initialScripts);
    expect(firstLoad.some(hasValuation)).toBe(false);
    expect(firstLoad.some((body) => body.includes('Symbol.for("radix-ui")') || body.includes('"cmdk-root"'))).toBe(false);

    let valuationRequested = false;
    let releaseChunk: () => void = () => {};
    const holdInteractiveChunks = new Promise<void>(resolve => { releaseChunk = resolve; });
    await page.route(/\/_next\/static\/chunks\/[^/]+\.js$/, async route => {
      const response = await route.fetch();
      const source = await response.text();
      const valuationChunk = hasValuation(source);
      if (valuationChunk) valuationRequested = true;
      const delay = new Promise(resolve => setTimeout(resolve, 400));
      // Keep these modules pending during keyboard operations even on a slow runner.
      if (valuationChunk || source.includes('"command-search"')) {
        await Promise.all([delay, holdInteractiveChunks]);
      } else {
        await delay;
      }
      await route.fulfill({ response });
    });

    const valuation = perspectives.getByRole("tab", { name: "Valuation" });
    try {
      await valuation.click();
      await expect.poll(() => valuationRequested).toBe(true);
      await expect(valuation).toHaveAttribute("aria-selected", "true");
      const search = page.getByRole("banner").getByRole("button", { name: "Search", exact: true });
      if (isMobile) await search.click();
      else await page.keyboard.press("ControlOrMeta+k");
      await page.keyboard.type("SYNT");
      const input = page.getByRole("combobox", { name: "Search", exact: true });
      await expect(input).toBeFocused();
      await expect(input).toHaveValue("SYNT");
      await page.keyboard.press("Escape");
      await expect(input).toBeHidden();
    } finally {
      releaseChunk();
    }
    await expect(page.getByRole("heading", { name: /^(Adjust assumptions|Scenario model)$/ })).toBeVisible();
  });
}

test("a direct Valuation link keeps its visible placeholder until the chunk arrives", async ({ page }) => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL?.startsWith("http://127.0.0.1:"), "Requires a local synthetic preview.");
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await desk(page);

  let releaseLens = () => {};
  const holdLens = new Promise<void>(resolve => { releaseLens = resolve; });
  await page.route("**/api/backend/research/SYNT/lens/valuation?**", async route => {
    await holdLens;
    await route.fulfill({ json: lens("valuation") });
  });

  let releaseChunk = () => {};
  const holdChunk = new Promise<void>(resolve => { releaseChunk = resolve; });
  let chunkRequested = false;
  await page.route(/\/_next\/static\/chunks\/[^/]+\.js$/, async route => {
    const response = await route.fetch();
    if ((await response.text()).includes('"Adjust assumptions"')) {
      chunkRequested = true;
      await holdChunk;
    }
    await route.fulfill({ response });
  });

  const placeholder = page.getByRole("tabpanel").locator(".mx-loading-chart [data-slot='skeleton']");
  const content = page.getByRole("heading", { name: /^(Adjust assumptions|Scenario model)$/ });
  try {
    await page.goto("/research?ticker=SYNT&view=valuation", { waitUntil: "domcontentloaded" });
    await expect(placeholder).toBeVisible();
    await expect.poll(() => chunkRequested).toBe(true);

    const monitor = await placeholder.evaluateHandle(node => {
      let visibleOnEveryFrame = true;
      let frame: number;
      function check() {
        if (!document.getElementById("valuation-assumptions") &&
            (!node.isConnected || getComputedStyle(node).visibility !== "visible")) {
          visibleOnEveryFrame = false;
        }
        frame = requestAnimationFrame(check);
      }
      frame = requestAnimationFrame(check);
      return {
        stop: () => cancelAnimationFrame(frame),
        stayedVisible: () => visibleOnEveryFrame,
      };
    });
    try {
      releaseLens();
      // The quote confirms React has consumed the lens response while the workbench is still held.
      await expect(page.locator(".mx-security-amount")).toHaveText(/120\.00/);
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await expect(placeholder).toBeVisible();
      releaseChunk();
      await expect(content).toBeVisible();
      expect(await monitor.evaluate(observation => observation.stayedVisible())).toBe(true);
    } finally {
      await monitor.evaluate(observation => observation.stop());
      await monitor.dispose();
    }
  } finally {
    releaseLens();
    releaseChunk();
  }
  await expect(placeholder).toBeHidden();
});
