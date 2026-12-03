import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import type { IntegrationOverview, ResearchShell } from "../lib/types";

test.describe("workspace overlays", () => {
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires the seeded preview.");

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.emulateMedia({ reducedMotion: "reduce" });
  });

  test("Escape closes the finder before the research list", async ({ page }) => {
    await page.setViewportSize({ width: 900, height: 700 });
    await page.goto("/research?ticker=NVDA");
    const trigger = page.locator(".mx-security-switcher");
    await trigger.click();
    const list = page.getByRole("dialog", { name: "Research list", exact: true });
    const search = list.getByRole("button", { name: "Search", exact: true });
    await search.click();
    const finder = page.getByRole("dialog", { name: "Search", exact: true });
    await expect(finder).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(finder).toHaveCount(0);
    await expect(search).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(list).toHaveCount(0);
    await expect(trigger).toBeFocused();
  });

  test("desktop P&L help leaves the headline figures visible", async ({ page, isMobile }) => {
    test.skip(isMobile);
    const { promise: releaseOverview, resolve } = Promise.withResolvers<void>();
    await page.route("**/api/backend/dashboard/lens/overview?**", async route => {
      await releaseOverview;
      await route.continue();
    });
    const help = page.getByRole("dialog", { name: "Period net P&L" });
    const reading = page.locator(".mx-overview-history .mx-data-body .mx-period-figure");
    try {
      await page.goto("/");
      await page.getByRole("button", { name: "Period net P&L explained" }).first().click();
      await expect(help).toHaveCSS("opacity", "1");
      await expect(reading).toHaveCount(0);
    } finally {
      resolve();
    }
    await expect(reading).toBeVisible();
    await expect.poll(async () => {
      const amount = (await reading.boundingBox())!;
      const popover = (await help.boundingBox())!;
      const overlapX = popover.x < amount.x + amount.width && amount.x < popover.x + popover.width;
      const overlapY = popover.y < amount.y + amount.height && amount.y < popover.y + popover.height;
      return overlapX && overlapY;
    }).toBe(false);
  });

  test("keyboard readers can scroll help in a short window", async ({ page }) => {
    await page.setViewportSize({ width: 670, height: 300 });
    await page.goto("/");
    const trigger = page.getByRole("button", { name: "Period net P&L explained" }).first();
    await trigger.focus();
    await page.keyboard.press("Enter");
    const help = page.getByRole("dialog", { name: "Period net P&L" });
    const close = help.getByRole("button", { name: "Close explanation" });
    await expect(close).toBeFocused();
    const region = help.getByRole("region", { name: "Period net P&L" });
    await page.keyboard.press("Tab");
    await expect(region).toBeFocused();
    await page.keyboard.press("End");
    await expect.poll(() => region.evaluate(node => node.scrollTop)).toBeGreaterThan(0);
    await page.keyboard.press("Escape");
    await expect(help).toHaveCount(0);
    await expect(trigger).toBeFocused();
  });

  test("a holding sheet hides background landmarks and restores focus", async ({ page }) => {
    await page.goto("/holdings");
    const trigger = page.locator(".mx-table-button:visible, .mx-holding-mobile:visible").first();
    await trigger.focus();
    await page.keyboard.press("Space");
    const sheet = page.getByRole("dialog", { name: "Holding detail" });
    await expect(sheet).toBeVisible();
    await expect(page.getByRole("main")).toHaveCount(0);
    await expect(sheet.getByRole("button", { name: "Close holding detail" })).toBeFocused();
    await expect(sheet).toHaveCSS("opacity", "1");
    expect((await new AxeBuilder({ page }).include('[role="dialog"]').analyze()).violations).toEqual([]);
    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
    await expect(trigger).toBeFocused();
  });

  test("research removal alertdialog suppresses J/K and removes the original ticker", async ({ page }) => {
    const stamp = "2026-11-11T16:30:00Z";
    const instruments = [
      { ticker: "SYN1", watchlistTicker: "SYN1", name: "Synthetic One", exchange: "NMS", status: "ready", order: 0, lastRunId: "syn", held: false, watchlisted: true, isFund: false, categoryId: "core", exposureGbp: 0, directValueGbp: 0, gics: null },
      { ticker: "SYN2", watchlistTicker: "SYN2", name: "Synthetic Two", exchange: "NMS", status: "ready", order: 1, lastRunId: "syn", held: false, watchlisted: true, isFund: false, categoryId: "core", exposureGbp: 0, directValueGbp: 0, gics: null },
    ];
    let list = [...instruments];
    const removed: Array<{ path: string; body: unknown }> = [];
    await page.route("**/api/backend/research/shell*", (route) => route.fulfill({ json: {
      status: { runId: "syn", overall: "fresh", artifacts: [] },
      watchlistCategories: [{ id: "core", labelZh: "核心", labelEn: "Core" }],
      instruments: list,
    } }));
    await page.route("**/api/backend/research/*/lens/*", (route) => {
      const ticker = new URL(route.request().url()).pathname.split("/")[4];
      return route.fulfill({ json: {
        ticker, view: "overview", runId: "syn", generatedAt: stamp, fundamentals: { metrics: {} },
        context: { quote: { ticker, price: 100, currency: "USD", asOf: stamp, source: "synthetic", exchange: "NMS" }, assetType: "EQUITY", capabilities: [], datasets: [] },
      } });
    });
    await page.route("**/api/backend/research/*/prices*", (route) => {
      const ticker = new URL(route.request().url()).pathname.split("/")[4];
      return route.fulfill({ json: { ticker, currency: "USD", actualInterval: "1d", points: [{ date: "2026-11-10", close: 99 }, { date: "2026-11-11", close: 100 }] } });
    });
    await page.route("**/api/backend/watchlist/*", (route) => {
      const path = new URL(route.request().url()).pathname;
      const body = route.request().postDataJSON();
      removed.push({ path, body });
      const target = decodeURIComponent(path.split("/").at(-1)!);
      list = list.filter((item) => item.ticker !== target);
      return route.fulfill({ json: { ok: true } });
    });

    await page.goto("/research?ticker=SYN1");
    const selection = page.locator(".mx-security-switcher");
    await expect(selection).toContainText("Synthetic One");
    await page.getByRole("button", { name: "More actions", exact: true }).click();
    await page.getByRole("menuitem", { name: "Remove from research list" }).click();
    const alert = page.getByRole("alertdialog", { name: /Remove SYN1/ });
    const cancel = alert.getByRole("button", { name: "Cancel", exact: true });
    await expect(cancel).toBeFocused();

    // J and K must not move the research selection while the confirmation is open.
    await page.keyboard.press("j");
    await expect(page).toHaveURL(/ticker=SYN1/);
    await expect(selection).toContainText("Synthetic One");
    await page.keyboard.press("k");
    await expect(page).toHaveURL(/ticker=SYN1/);
    await expect(selection).toContainText("Synthetic One");
    await expect(cancel).toBeFocused();

    const [response] = await Promise.all([
      page.waitForResponse(response =>
        new URL(response.url()).pathname === "/api/backend/watchlist/SYN1" && response.request().method() === "POST"),
      alert.getByRole("button", { name: "Remove", exact: true }).click(),
    ]);
    expect(response.ok()).toBe(true);
    await expect(alert).toHaveCount(0);
    expect(removed).toEqual([{ path: "/api/backend/watchlist/SYN1", body: { action: "remove" } }]);
    await expect(selection).toContainText("Synthetic Two");
  });

  test("Escape closes an expanded select listbox before its parent overlay", async ({ page, request }) => {
    // 1. Model-provider dialog and OAuth connection sheet
    const overview = await (await request.get("/api/backend/settings/integrations")).json() as IntegrationOverview;
    overview.integrations = overview.integrations.map((item) => ({ ...item, configured: false, enabled: false }));
    await page.route("**/api/backend/settings/integrations", (route) => route.fulfill({ json: overview }));
    await page.goto("/settings?tab=models");
    await page.getByRole("button", { name: "Choose a provider", exact: true }).click();
    const providerDialog = page.getByRole("dialog", { name: "Connect your model", exact: true });
    await expect(providerDialog).toBeVisible();
    await providerDialog.getByRole("combobox", { name: "Model provider" }).click();
    await expect(providerDialog.getByRole("option", { name: "Anthropic", exact: true })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("option", { name: "Anthropic", exact: true })).toHaveCount(0);
    await expect(providerDialog).toBeVisible();

    // Open the OAuth sheet from the dialog and verify its model listbox stays portalled inside the sheet.
    await providerDialog.getByRole("button", { name: "Continue" }).click();
    const oauthSheet = page.getByRole("dialog", { name: "Connect OpenAI", exact: true });
    await expect(oauthSheet).toBeVisible();
    await oauthSheet.getByRole("combobox", { name: "Model" }).click();
    await expect(oauthSheet.getByRole("option").first()).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(oauthSheet.getByRole("option")).toHaveCount(0);
    await expect(oauthSheet).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(oauthSheet).toHaveCount(0);

    // Reopen the model-provider dialog cleanly and confirm a second Escape closes it.
    await page.reload();
    await page.getByRole("button", { name: "Choose a provider", exact: true }).click();
    await expect(providerDialog).toBeVisible();
    await providerDialog.getByRole("combobox", { name: "Model provider" }).click();
    await expect(providerDialog.getByRole("option", { name: "Anthropic", exact: true })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(providerDialog).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(providerDialog).toHaveCount(0);

    // 2. Note editor sheet
    await page.route("**/api/backend/research/NVDA/journal*", (route) => route.fulfill({ json: {
      ticker: "NVDA",
      baselineModelId: null,
      notes: [],
      models: [{
        id: "model-1",
        savedAt: "2026-11-10T10:00:00Z",
        preview: { horizon: 5, basis: { currency: "USD" }, scenarios: { base: { value: 150 } } },
      }],
    } }));
    await page.goto("/research?ticker=NVDA&view=ledger");
    await page.getByRole("button", { name: "New note", exact: true }).click();
    const noteSheet = page.getByRole("dialog", { name: "New note", exact: true });
    await expect(noteSheet).toBeVisible();
    await noteSheet.getByRole("combobox", { name: "Related model version" }).click();
    await expect(noteSheet.getByRole("option").first()).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(noteSheet.getByRole("option")).toHaveCount(0);
    await expect(noteSheet).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(noteSheet).toHaveCount(0);

    // 3. Fullscreen price chart dialog keeps its advanced Select listboxes portalled inside the dialog
    await page.goto("/research?ticker=NVDA&view=technical");
    await page.getByRole("button", { name: "Full chart", exact: true }).click();
    const fullChart = page.getByRole("dialog", { name: /NVDA.*Full chart/ });
    await expect(fullChart).toBeVisible();
    await fullChart.getByRole("button", { name: "Advanced", exact: true }).click();
    await fullChart.getByRole("combobox", { name: "Price axis" }).click();
    await expect(fullChart.getByRole("option", { name: "Log", exact: true })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(fullChart.getByRole("option", { name: "Log", exact: true })).toHaveCount(0);
    await expect(fullChart).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(fullChart).toHaveCount(0);
  });

  test("composing Backspace leaves both comparison companies selected", async ({ page }) => {
    await page.goto("/research?ticker=NVDA&compare=on&peers=AAPL");
    const dialog = page.getByRole("dialog", { name: "Compare companies" });
    const input = dialog.getByRole("combobox", { name: "Up to 4 companies" });
    const chips = dialog.locator('[data-slot="picker-chip-label"]');
    await expect(chips).toHaveCount(2);
    await input.focus();
    await expect(input).toHaveValue("");
    await input.dispatchEvent("keydown", { key: "Backspace", isComposing: true });
    await expect(chips).toHaveCount(2);
    await expect(page).toHaveURL(/peers=AAPL/);

    await input.press("Backspace");
    await expect(chips).toHaveCount(1);
    await expect(page).not.toHaveURL(/peers=AAPL/);
  });

  test("successive Escapes close the company list then its dialog and retain the peer", async ({ page }) => {
    await page.goto("/research?ticker=NVDA&compare=on&peers=AAPL");
    const dialog = page.getByRole("dialog", { name: "Compare companies" });
    const input = dialog.getByRole("combobox", { name: "Up to 4 companies" });
    const list = dialog.getByRole("listbox", { name: "Up to 4 companies" });
    await input.click();
    await expect(list).toBeVisible();
    await expect(input).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(list).toHaveCount(0);
    await expect(dialog).toBeVisible();
    await expect(input).toBeFocused();
    await expect(dialog.getByRole("button", { name: /^Remove AAPL/ })).toBeVisible();

    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(page).toHaveURL(/peers=AAPL/);
    await page.getByRole("button", { name: "Compare", exact: true }).click();
    await expect(dialog.getByRole("button", { name: /^Remove AAPL/ })).toBeVisible();
  });

  test("successive Escapes close the model list then its connection sheet", async ({ page, request }) => {
    const overview = await (await request.get("/api/backend/settings/integrations")).json() as IntegrationOverview;
    overview.integrations = overview.integrations.map((item) => ({ ...item, configured: false, enabled: false }));
    await page.route("**/api/backend/settings/integrations", (route) => route.fulfill({ json: overview }));
    await page.goto("/settings?tab=models");
    await page.getByRole("button", { name: "Choose a provider", exact: true }).click();
    const provider = page.getByRole("dialog", { name: "Connect your model" });
    await provider.getByRole("combobox", { name: "Model provider" }).click();
    await provider.getByRole("option", { name: "Anthropic", exact: true }).click();
    await provider.getByRole("button", { name: "Continue" }).click();
    const sheet = page.getByRole("dialog", { name: "Connect Anthropic" });
    const model = sheet.getByRole("combobox", { name: "Model to test" });
    await expect(model).toHaveValue(/claude-/);
    const label = await model.inputValue();
    await model.click();
    const list = sheet.getByRole("listbox", { name: "Model to test" });
    await expect(list).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(list).toHaveCount(0);
    await expect(model).toBeFocused();
    await expect(model).toHaveValue(label);

    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
  });

  test("the related model clear button has its own touch target", async ({ page, isMobile }) => {
    test.skip(!isMobile, "Touch target on the mobile project.");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/api/backend/research/NVDA/journal*", (route) => route.fulfill({ json: {
      ticker: "NVDA",
      baselineModelId: null,
      notes: [],
      models: [{
        id: "model-1",
        savedAt: "2026-11-10T10:00:00Z",
        preview: { horizon: 5, basis: { currency: "USD" }, scenarios: { base: { value: 150 } } },
      }],
    } }));
    await page.goto("/research?ticker=NVDA&view=ledger");
    await page.getByRole("button", { name: "New note", exact: true }).tap();
    const dialog = page.getByRole("dialog", { name: "New note", exact: true });
    const picker = dialog.getByRole("combobox", { name: "Related model version" });
    await picker.tap();
    await dialog.getByRole("option").first().tap();
    const clear = dialog.getByRole("button", { name: "Clear", exact: true });
    await expect(clear).toBeVisible();
    const targets = await clear.evaluate((button) => {
      const rect = button.getBoundingClientRect();
      const trigger = button.previousElementSibling!.getBoundingClientRect();
      return { width: rect.width, height: rect.height, space: rect.left - trigger.right };
    });
    expect(targets.width).toBeGreaterThanOrEqual(44);
    expect(targets.height).toBeGreaterThanOrEqual(44);
    expect(targets.space).toBeGreaterThanOrEqual(0);
    await clear.tap();
    await expect(clear).toHaveCount(0);
    await expect(picker).toHaveText("");
    await expect(dialog.getByRole("listbox")).toHaveCount(0);
  });

  test("company comparison exposes full long labels and retains its pinned company", async ({ page, request, isMobile }) => {
    const directory = await (await request.get("/api/backend/research/shell")).json() as ResearchShell;
    const sample = directory.instruments.find((item) => item.ticker === "NVDA")!;
    const company = "Synthetic International Holdings " + "有限责任公司全球投资".repeat(8);
    await page.route("**/api/backend/research/shell", (route) => route.fulfill({ json: {
      ...directory, instruments: [...directory.instruments, { ...sample, ticker: "SYN", name: company }],
    } }));
    if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/research?ticker=NVDA&compare=on");
    const dialog = page.getByRole("dialog", { name: "Compare companies" });
    const field = dialog.getByRole("combobox", { name: "Up to 4 companies" });
    await field.fill("Synthetic International");
    const option = dialog.getByRole("option", { name: "SYN · " + company, exact: true });
    await expect(option).toBeVisible();
    await option.click();

    const selected = dialog.locator('[data-slot="picker-chip-label"]').filter({ hasText: company });
    await expect(selected).toBeVisible();
    const truncated = () => selected.evaluate((element) => element.scrollWidth > element.clientWidth);
    if (isMobile) {
      expect(await truncated()).toBe(false);
    } else {
      expect(await truncated()).toBe(true);
      await selected.hover();
      await expect(page.locator('[data-slot="tooltip-content"]').filter({ hasText: company })).toBeVisible();
    }
    const remove = dialog.getByRole("button", { name: "Remove SYN · " + company });
    if (isMobile) {
      const box = (await remove.boundingBox())!;
      expect(box.width).toBeGreaterThanOrEqual(44);
      expect(box.height).toBeGreaterThanOrEqual(44);
      const trigger = (await dialog.locator('[data-slot="combobox-trigger"]').boundingBox())!;
      expect(box.x + box.width <= trigger.x || box.y + box.height <= trigger.y || box.y >= trigger.y + trigger.height).toBe(true);
      await remove.tap();
    } else {
      await remove.click();
    }
    await expect(selected).toHaveCount(0);
    await expect(dialog.locator('[data-slot="picker-chip-label"]').filter({ hasText: "NVDA" })).toBeVisible();
    await expect(dialog.getByRole("button", { name: /^Remove NVDA/ })).toHaveCount(0);
  });

  test("AlertDialog uses the shared dialog surface tokens and scrolling body", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("mantine-color-scheme-value", "auto"));
    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    await page.route("**/api/backend/settings/assistant", (route) => route.fulfill({ json: {
      enabled: false, route: null, acceptedDestination: null, acceptedConsentRevision: null, acceptedAt: null, reasoning: null,
      backgroundBriefsEnabled: true, shareValuationAssumptions: true, consentRevision: 2,
      revision: 1, updatedAt: "2026-01-01T00:00:00Z", providers: [], integrations: [],
    } }));
    await page.goto("/settings?tab=assistant");
    await page.getByRole("button", { name: "Delete conversations", exact: true }).click();
    const alert = page.getByRole("alertdialog", { name: "Delete all conversations?" });
    await expect(alert).toBeVisible();
    await expect(alert).toHaveCSS("border-radius", "26px");
    await expect(alert).toHaveCSS("box-shadow", "none");
    await expect(alert).toHaveCSS("border-top-width", "1px");
    expect(await alert.evaluate((el) => getComputedStyle(el).maxHeight)).not.toBe("none");
    await expect(alert.locator(".tm-overlay-body")).toHaveCSS("overflow-y", "auto");

    await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
    await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", "light");
    await expect(alert).not.toHaveCSS("box-shadow", "none");
  });

  test("mobile MaxAI citations show external credit while preserving link activation", async ({ page, isMobile }) => {
    test.skip(!isMobile, "Touch evidence visibility on the mobile project.");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/api/backend/profile", (route) => route.fulfill({ json: { accountLabels: {}, assistantEnabled: true } }));
    await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: { ready: true, code: null } }));
    await page.route("**/api/backend/assistant/roles/daily/reading", (route) => route.fulfill({
      contentType: "application/x-ndjson",
      body: JSON.stringify({
        type: "result",
        reading: {
          role: "daily", version: "synthetic", asOf: "2026-11-11T16:30:00Z",
          lines: [{
            section: "market",
            zh: "外媒报道了主要市场动态。",
            en: "External reporting noted the session move.",
            evidence: {
              source: "publisher",
              publisher: "Example Wire",
              tool: "sector_headline",
              evidenceId: "ev_ext",
              arguments: { url: "https://example.org/story", credit: "Synthetic News Credit" },
            },
          }],
        },
      }) + "\n",
    }));

    await page.goto("/");
    const digest = page.locator(".mx-digest");
    await digest.locator(".mx-digest-toggle").click();
    await digest.getByRole("button", { name: /^Example Wire .*opens in a new tab/ }).tap();
    const preview = page.locator(".mx-citation-preview");
    await expect(preview).toContainText("Synthetic News Credit");
    const link = preview.getByRole("link", { name: /Open record.*opens in a new tab/ });
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute("href", "https://example.org/story");
    await expect(link).toHaveAttribute("target", "_blank");
  });

  const drawerSwipeChunk = "--drawer-swipe-strength";

  async function waitForDrawerPreload(page: Page) {
    const downloaded = page.waitForEvent("response", async response =>
      response.request().resourceType() === "script" &&
      new URL(response.url()).pathname.startsWith("/_next/static/chunks/") &&
      (await response.text()).includes(drawerSwipeChunk)
    );
    await page.goto("/");
    await downloaded;
    await page.waitForLoadState("networkidle");
  }

  test.describe("phone Help after idle preload", () => {
    test.use({ hasTouch: true });

    for (const reducedMotion of ["no-preference", "reduce"] as const) {
      test(`the first tap plays the real drawer entrance (${reducedMotion})`, async ({ page, browserName }, testInfo) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.emulateMedia({ reducedMotion });
        await waitForDrawerPreload(page);
        await page.evaluate(() => document.fonts.ready);
        const trigger = page.getByRole("button", { name: "Period net P&L explained" }).first();
        const help = page.getByRole("dialog", { name: "Period net P&L", exact: true });
        const monitor = await page.evaluateHandle(() => {
          const samples: Array<{ slot: string | undefined; top: number; baseTop: number; height: number; offset: number; opacity: number } | null> = [];
          const runs: Record<string, number> = {};
          let cancels = 0;
          const isPanel = (target: EventTarget | null): target is HTMLElement =>
            target instanceof HTMLElement && target.matches('.tm-overlay-surface[role="dialog"]:not([hidden])');
          const onRun = (event: TransitionEvent) => {
            if (isPanel(event.target)) runs[event.propertyName] = (runs[event.propertyName] ?? 0) + 1;
          };
          const onCancel = (event: TransitionEvent) => {
            if (isPanel(event.target)) cancels += 1;
          };
          document.addEventListener("transitionrun", onRun, true);
          document.addEventListener("transitioncancel", onCancel, true);
          function sample() {
            const panel = document.querySelector<HTMLElement>('.tm-overlay-surface[role="dialog"]:not([hidden])');
            if (panel) {
              panel.getAnimations();
              const { top, height } = panel.getBoundingClientRect();
              const baseTop = panel.offsetTop;
              const { transform, opacity } = getComputedStyle(panel);
              const offset = new DOMMatrixReadOnly(transform === "none" ? undefined : transform).m42;
              samples.push({ slot: panel.dataset.slot, top, baseTop, height, offset, opacity: Number(opacity) });
            } else if (samples.length) {
              samples.push(null);
            }
            frame = requestAnimationFrame(sample);
          }
          let frame = requestAnimationFrame(sample);
          return () => {
            cancelAnimationFrame(frame);
            document.removeEventListener("transitionrun", onRun, true);
            document.removeEventListener("transitioncancel", onCancel, true);
            return { samples, runs, cancels };
          };
        });

        await trigger.tap();
        await expect(help).toHaveAttribute("data-swipe-direction", "down");
        await expect(help).toHaveCSS("opacity", "1");
        await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
        const { samples: frames, runs, cancels } = await monitor.evaluate(stop => stop());
        await monitor.dispose();
        await testInfo.attach("drawer frames", { body: JSON.stringify({ frames, runs, cancels }), contentType: "application/json" });
        expect(cancels, "the drawer entrance transition must not be cancelled").toBe(0);
        const expectedRuns = reducedMotion === "reduce" ? ["opacity"] : ["opacity", "transform"];
        for (const property of expectedRuns) {
          expect(runs[property], `the drawer ${property} transition must start once`).toBe(1);
        }
        for (const [property, count] of Object.entries(runs)) {
          expect(count, `the drawer ${property} transition must run only once`).toBeLessThanOrEqual(1);
        }
        expect(frames.length).toBeGreaterThan(2);
        expect(frames.some(frame => frame && frame.opacity < 0.5), "the entrance fades in").toBe(true);
        const settled = frames.at(-1)!;
        expect(settled.opacity).toBe(1);
        expect(Math.abs(settled.offset)).toBeLessThanOrEqual(1);
        if (reducedMotion === "no-preference") {
          expect(frames.some(frame => frame && frame.offset > settled.height / 2), "the drawer enters from below").toBe(true);
        }
        const unbrokenTransition = cancels === 0 &&
          expectedRuns.every(property => runs[property] === 1) &&
          Object.values(runs).every(count => count <= 1);
        let preceding = null;
        let completionGlitches = 0;
        for (let index = 0; index < frames.length; index++) {
          const frame = frames[index];
          expect(frame, "the panel must remain mounted through entry").not.toBeNull();
          if (!frame) continue;
          expect(frame.slot).toBe("drawer-popup");
          expect(Math.abs(frame.height - settled.height), "height").toBeLessThanOrEqual(1);
          // Compare offsetTop directly: in WebKit, getBoundingClientRect().top and getComputedStyle().transform
          // can sample different instants of a live transition within the same animation frame callback.
          expect(Math.abs(frame.baseTop - settled.top), "top before the entry transform").toBeLessThanOrEqual(1);
          if (reducedMotion === "reduce") {
            expect(Math.abs(frame.top - settled.top)).toBeLessThanOrEqual(1);
          } else {
            expect(Math.abs(frame.offset / frame.height - (1 - frame.opacity)), "slide and fade stay in sync").toBeLessThanOrEqual(0.03);
          }
          // In WebKit, the frame right before an unbroken accelerated transition settles can read back an
          // earlier interpolated sample while transitionrun === 1 for the expected properties and transitioncancel === 0.
          const next = frames[index + 1];
          const regressed = Boolean(preceding && (frame.top > preceding.top + 1 || frame.opacity < preceding.opacity - 0.02));
          const completionGlitch = Boolean(
            browserName === "webkit" &&
            regressed && unbrokenTransition && completionGlitches === 0 && preceding && preceding.opacity < 1 &&
            next && next.opacity === 1 && Math.abs(next.top - settled.top) <= 1,
          );
          if (completionGlitch) {
            completionGlitches += 1;
            continue;
          }
          if (preceding) {
            expect(frame.top, "the drawer must not slide down again").toBeLessThanOrEqual(preceding.top + 1);
            expect(frame.opacity, "the drawer must not fade out again").toBeGreaterThanOrEqual(preceding.opacity - 0.02);
          }
          preceding = frame;
        }
      });
    }

    test("phone Help preloads without requestIdleCallback", async ({ page }) => {
      await page.setViewportSize({ width: 390, height: 844 });
      await page.addInitScript(() => Object.defineProperty(window, "requestIdleCallback", { value: undefined }));
      await waitForDrawerPreload(page);
      await page.getByRole("button", { name: "Period net P&L explained" }).first().tap();
      await expect(page.getByRole("dialog", { name: "Period net P&L", exact: true }))
        .toHaveAttribute("data-swipe-direction", "down");
    });

    test("phone Help stays open through landscape and back to portrait", async ({ page }) => {
      await page.setViewportSize({ width: 390, height: 844 });
      await waitForDrawerPreload(page);
      const trigger = page.locator('button[aria-label="Period net P&L explained"]').first();
      const reading = page.getByText(/It is an amount, not a return/);
      await trigger.tap();
      await expect(page.locator(".mx-help-sheet").filter({ has: reading })).toBeVisible();
      await expect(trigger).toHaveAttribute("aria-expanded", "true");

      await page.setViewportSize({ width: 844, height: 390 });
      await expect(page.locator(".mx-help-popover").filter({ has: reading })).toBeVisible();
      await expect(page.locator(".mx-help-sheet")).toHaveCount(0);
      await expect(trigger).toHaveAttribute("aria-expanded", "true");

      await page.setViewportSize({ width: 390, height: 844 });
      await expect(page.locator(".mx-help-sheet").filter({ has: reading })).toBeVisible();
      await expect(page.locator(".mx-help-popover")).toHaveCount(0);
      await expect(trigger).toHaveAttribute("aria-expanded", "true");
      await page.keyboard.press("Escape");
      await expect(page.locator(".mx-help-sheet")).toHaveCount(0);
      await expect(trigger).toHaveAttribute("aria-expanded", "false");
    });
  });

  test("phone Help keeps the reading and page when the drawer chunk fails", async ({ page, isMobile }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    let blocked = 0;
    await page.route("**/_next/static/chunks/*.js", async route => {
      const response = await route.fetch();
      if (!(await response.text()).includes(drawerSwipeChunk)) return route.fulfill({ response });
      blocked += 1;
      await route.abort();
    });
    await page.goto("/");
    const trigger = page.getByRole("button", { name: "Period net P&L explained" }).first();
    await trigger.click();
    // Let the production loader's network retry fail before checking the dialog.
    await expect.poll(() => blocked).toBeGreaterThanOrEqual(2);
    const help = page.getByRole("dialog", { name: "Period net P&L", exact: true });
    await expect(help).toHaveAttribute("data-slot", "dialog-content");
    await expect(help.getByText(/It is an amount, not a return/)).toBeVisible();
    await expect(help).toContainClass("mx-help-sheet");
    expect(await help.evaluate(dialog => parseFloat(getComputedStyle(dialog).maxHeight) / innerHeight)).toBeCloseTo(0.9);
    const close = help.getByRole("button", { name: "Close explanation" });
    await expect(close).toHaveCSS("height", isMobile ? "44px" : "40px");
    await close.click();
    await expect(help).toHaveCount(0);
    await expect(trigger).toBeFocused();
    await expect(page.locator(".mx-overview-portfolio")).toBeVisible();
    await expect(page.getByText("This page could not be displayed")).toHaveCount(0);
  });

  for (const action of ["Escape", "outside tap", "navigation", "release"] as const) {
    test(`phone Help waits for a held drawer chunk with ${action}`, async ({ page, isMobile }) => {
      await page.setViewportSize({ width: 390, height: 844 });
      const held = Promise.withResolvers<void>();
      const released = Promise.withResolvers<void>();
      let requested = false;
      await page.route("**/_next/static/chunks/*.js", async route => {
        const response = await route.fetch();
        if (!(await response.text()).includes(drawerSwipeChunk)) return route.fulfill({ response });
        requested = true;
        await held.promise;
        await route.fulfill({ response });
        released.resolve();
      });
      await page.goto("/", { waitUntil: "domcontentloaded" });
      const trigger = page.locator('button[aria-label="Period net P&L explained"]').first();
      const help = page.getByRole("dialog", { name: "Period net P&L", exact: true });
      try {
        if (isMobile) await trigger.tap();
        else await trigger.click();
        await expect.poll(() => requested).toBe(true);
        await expect(help).toHaveCount(0);
        await expect(trigger).toHaveAttribute("aria-expanded", "false");
        if (action === "Escape") await page.keyboard.press("Escape");
        if (action === "outside tap") {
          const portfolio = page.locator(".mx-overview-portfolio");
          const options = { position: { x: 4, y: 4 } };
          if (isMobile) await portfolio.tap(options);
          else await portfolio.click(options);
        }
        if (action === "navigation") await page.evaluate(() => history.pushState(null, "", "/?pendingHelpNavigation=1"));
      } finally {
        held.resolve();
      }
      await released.promise;
      if (action !== "release") {
        await page.waitForLoadState("networkidle");
        await expect(help).toHaveCount(0);
        await expect(trigger).toHaveAttribute("aria-expanded", "false");
      } else {
        await expect(help).toHaveAttribute("data-swipe-direction", "down");
        await expect(help.getByText(/It is an amount, not a return/)).toBeVisible();
        await expect(trigger).toHaveAttribute("aria-expanded", "true");
        await expect(help.getByRole("button", { name: "Close explanation" })).toBeFocused();
      }
    });
  }

  test("phone drawer supports swipe-to-dismiss", async ({ page, isMobile }) => {
    test.skip(!isMobile, "Phone bottom drawer gesture.");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    const trigger = page.getByRole("button", { name: "Period net P&L explained" }).first();
    await trigger.tap();
    const drawer = page.getByRole("dialog", { name: "Period net P&L" });
    await expect(drawer).toHaveAttribute("data-swipe-direction", "down");
    const handle = drawer.locator('[data-slot="drawer-swipe-handle"]');
    await expect(handle).toBeVisible();
    const dragFraction = await handle.evaluate(async (target) => {
      const box = target.getBoundingClientRect();
      const x = box.x + box.width / 2;
      const y = box.y + box.height / 2;
      const popup = target.closest('[role="dialog"]')!;
      const start = popup.getBoundingClientRect();
      const distance = start.height * 0.65;
      const dispatch = (type: string, clientY: number) => {
        // Mobile WebKit exposes TouchEvent but does not construct Touch objects.
        const touch = { identifier: 1, target, clientX: x, clientY };
        const touches = type === "touchend" ? [] : [touch];
        const event = new TouchEvent(type, { bubbles: true, cancelable: true });
        Object.defineProperties(event, {
          touches: { value: touches },
          targetTouches: { value: touches },
          changedTouches: { value: [touch] },
        });
        target.dispatchEvent(event);
      };
      dispatch("touchstart", y);
      for (let step = 1; step <= 10; step++) {
        await new Promise(requestAnimationFrame);
        dispatch("touchmove", y + distance * step / 10);
      }
      const moved = popup.getBoundingClientRect().y - start.y;
      dispatch("touchend", y + distance);
      return moved / start.height;
    });
    expect(dragFraction).toBeGreaterThan(0.5);
    await expect(drawer).toHaveCount(0);
    await expect(trigger).toBeFocused();
    await expect(trigger).toHaveAttribute("aria-expanded", "false");
  });

  test("phone drawer tracks visual-viewport resizes", async ({ page, isMobile }) => {
    test.skip(!isMobile, "Phone bottom drawer viewport adaptation.");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    await page.getByRole("button", { name: "Period net P&L explained" }).first().tap();
    const drawer = page.getByRole("dialog", { name: "Period net P&L" });
    const viewportEl = page.locator('[data-slot="drawer-viewport"]');
    await expect(drawer).toHaveAttribute("data-swipe-direction", "down");
    await expect.poll(() => viewportEl.evaluate((el) => el.style.getPropertyValue("--tm-drawer-available"))).toBe("844px");

    await page.setViewportSize({ width: 390, height: 520 });
    await expect.poll(() => viewportEl.evaluate((el) => el.style.getPropertyValue("--tm-drawer-available"))).toBe("520px");
    expect((await drawer.boundingBox())!.height).toBeLessThanOrEqual(520);

    // Simulate a soft keyboard reducing visualViewport.height by 220px.
    const keyboardApplied = await page.evaluate(() => {
      const vv = window.visualViewport;
      if (!vv) return false;
      const reduced = Math.max(200, window.innerHeight - 220);
      Object.defineProperty(vv, "height", { configurable: true, get: () => reduced });
      Object.defineProperty(vv, "offsetTop", { configurable: true, get: () => 0 });
      vv.dispatchEvent(new Event("resize"));
      return true;
    });
    expect(keyboardApplied).toBe(true);
    await expect.poll(() => viewportEl.evaluate((el) => el.style.getPropertyValue("--tm-keyboard-inset"))).toBe("220px");
    await expect.poll(() => viewportEl.evaluate((el) => el.style.getPropertyValue("--tm-drawer-available"))).toBe("300px");
    const box = (await drawer.boundingBox())!;
    expect(box.y + box.height).toBeLessThanOrEqual(301);
  });
});
