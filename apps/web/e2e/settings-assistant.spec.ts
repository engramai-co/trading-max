import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import type { AssistantModelRegistration, AssistantSettings, AssistantUpdate } from "../lib/types";
import { ASSISTANT_NAME, DISCLOSURE_REVISION } from "../workspace/assistant-settings";

async function open(page: Page, locale: "en" | "zh" = "en", connected = true, options?: {
  url?: string;
  failingModel?: string;
  freeformOnly?: boolean;
  initial?: Partial<AssistantSettings>;
  registrationConflict?: 403 | 409;
}) {
  const writes: AssistantUpdate[] = [];
  const tools: string[] = [];
  const registrations: AssistantModelRegistration[] = [];
  let erasures = 0;
  let settings: AssistantSettings = {
    enabled: false, route: connected ? null : "openai/model-a", acceptedDestination: null, acceptedConsentRevision: null, acceptedAt: null, reasoning: null,
    backgroundBriefsEnabled: true, shareValuationAssumptions: true, consentRevision: DISCLOSURE_REVISION,
    revision: 1, updatedAt: "2026-01-01T00:00:00Z",
    providers: [
      { provider: "openai", label: "OpenAI", baseUrl: "https://example.invalid/v1", models: ["model-a", "model-standard", "model-pro", "model-max"], defaultModel: "model-a", complexModels: ["model-pro", "model-max"], freeformModels: false, local: false, authMethod: "api_key" },
      { provider: "ollama", label: "Ollama", baseUrl: "http://127.0.0.1:11434/v1", models: [], defaultModel: null, freeformModels: true, local: true, authMethod: "optional_api_key" },
    ],
    integrations: connected ? [
      { provider: "openai", integrationId: "openai:default", revision: 1, lastTestStatus: "succeeded", configured: true, enabled: true, needsSecret: false, updatedAt: "" },
      { provider: "ollama", integrationId: "ollama:default", revision: 1, configured: true, enabled: true, needsSecret: false, lastTestStatus: "succeeded", model: "local/model", assistantModels: ["local/model", "local/second"], baseUrl: "http://127.0.0.1:8456/v1", updatedAt: "" },
    ] : [],
  };
  if (options?.freeformOnly) {
    settings.integrations = settings.integrations.filter((item) => item.provider === "ollama")
      .map((item) => ({ ...item, assistantModels: ["local/model"] }));
  }
  settings = { ...settings, ...options?.initial };
  await page.addInitScript((language) => localStorage.setItem("trading_max-locale", language), locale);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.route("**/api/backend/**", (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace("/api/backend", "");
    if (path === "/settings/assistant") {
      if (request.method() === "PUT") {
        const change: AssistantUpdate = request.postDataJSON();
        expect(change.expectedRevision).toBe(settings.revision);
        writes.push(change);
        const providerChanged = change.route && change.route.split("/")[0] !== settings.route?.split("/")[0];
        settings = { ...settings, ...(providerChanged ? { complexRoute: null } : {}), ...change,
          acceptedDestination: change.acceptedConsentRevision === null ? null : change.expectedConsentDestination ?? settings.acceptedDestination,
          revision: settings.revision + 1 } as AssistantSettings;
      }
      return route.fulfill({ json: settings });
    }
    if (path === "/settings/llm/providers/ollama/assistant/models" && request.method() === "POST") {
      const candidate: AssistantModelRegistration = request.postDataJSON();
      expect(candidate.expectedRevision).toBe(settings.revision);
      registrations.push(candidate);
      if (options?.registrationConflict && registrations.length === 1) {
        settings = { ...settings, revision: settings.revision + 1, backgroundBriefsEnabled: false };
        return route.fulfill({ status: options.registrationConflict, json: { detail: { code: "assistant_settings_changed" } } });
      }
      if (candidate.model === options?.failingModel) return route.fulfill({
        status: 422, json: { detail: { code: "assistant_tools_unsupported" } },
      });
      settings = { ...settings, revision: settings.revision + 1,
        integrations: settings.integrations.map((item) => item.provider === "ollama"
          ? { ...item, assistantModels: [...(item.assistantModels ?? []), candidate.model] } : item) };
      return route.fulfill({ json: settings });
    }
    if (path.endsWith("/assistant/test") && request.method() === "POST") {
      const { model } = request.postDataJSON();
      tools.push(model);
      if (model === options?.failingModel) return route.fulfill({
        status: 422, json: { detail: { code: "assistant_tools_unsupported" } },
      });
      return route.fulfill({ json: { status: "succeeded" } });
    }
    if (path === "/assistant/conversations" && request.method() === "DELETE") {
      erasures++;
      return route.fulfill({ status: 204 });
    }
    expect(request.method()).toBe("GET");
    return route.fulfill({ json: path === "/settings/integrations" ? {
      profile: { accountLabels: {} }, integrations: [], llmProviders: [], llmRoutePolicy: null,
    } : {} });
  });
  await page.goto(options?.url ?? "/settings?tab=assistant");
  await expect(page.getByRole("heading", { name: ASSISTANT_NAME })).toBeVisible();
  return { writes, tools, registrations, erasures: () => erasures };
}

test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Use an isolated local web build.");

for (const scheme of ["dark", "light"] as const) {
  test(`pending switches use disabled colours and respect reduced motion in ${scheme}`, async ({ page }) => {
    await page.addInitScript((value) => localStorage.setItem("mantine-color-scheme-value", value), scheme);
    await open(page);
    await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", scheme);

    const checked = page.getByRole("switch", { name: "Write briefs in the background" });
    const unchecked = page.getByRole("switch", { name: "Share saved valuation assumptions" });
    await unchecked.click();
    await expect(unchecked).not.toBeChecked();
    await expect(unchecked).toBeEnabled();

    const checkedThumb = checked.locator('[data-slot="switch-thumb"]');
    await expect(checkedThumb).toHaveCSS("transition-duration", "0s");
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await expect(checkedThumb).toHaveCSS("transition-duration", "0.12s");
    await page.emulateMedia({ reducedMotion: "reduce" });
    await expect(checkedThumb).toHaveCSS("transition-duration", "0s");

    let releaseSave!: () => void;
    const saving = new Promise<void>((resolve) => { releaseSave = resolve; });
    await page.route("**/api/backend/settings/assistant", async (route) => {
      if (route.request().method() === "PUT") await saving;
      await route.fallback();
    });
    try {
      await checked.click();
      await expect(checked).toBeChecked();
      await expect(unchecked).not.toBeChecked();
      for (const control of [checked, unchecked]) {
        await expect(control).toBeDisabled();
        await expect(control.locator("..")).toHaveCSS("opacity", "0.5");
      }
      await expect(checked).toHaveAttribute("aria-busy", "true");
      await expect(unchecked).not.toHaveAttribute("aria-busy", "true");
    } finally {
      releaseSave();
    }
    await expect(checked).toBeEnabled();
  });
}

test("consent, enablement, provider choice and conversation deletion are independent", async ({ page }) => {
  const { writes, tools, erasures } = await open(page);
  const enable = page.getByRole("switch", { name: "Enable " + ASSISTANT_NAME });
  const background = page.getByRole("switch", { name: "Write briefs in the background" });
  const assumptions = page.getByRole("switch", { name: "Share saved valuation assumptions" });
  const withdraw = page.getByRole("button", { name: "Withdraw consent" });
  const dialog = page.getByRole("dialog");
  await expect(enable).not.toBeChecked();
  const probe = page.getByRole("button", { name: "Test tool calls" });
  await expect(probe).toBeDisabled();
  await expect(background).toBeChecked();
  await expect(assumptions).toBeChecked();
  await enable.focus();
  await enable.press("Space");
  await expect(dialog).toContainText("OpenAI (model-a, model-pro)");
  await expect(dialog).toContainText("holdings and amounts");
  await expect(dialog).toContainText("daily run cap");
  await expect(dialog).toContainText("growth and discount rates");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  expect(writes).toHaveLength(0);
  await assumptions.click();
  await expect(assumptions).not.toBeChecked();
  await enable.click();
  await dialog.getByRole("button", { name: "Agree and enable" }).click();
  await expect(enable).toBeChecked();
  await background.click();
  await expect(background).not.toBeChecked();
  await enable.click();
  await expect(enable).not.toBeChecked();
  await expect(withdraw).toBeEnabled();
  await expect(probe).toBeDisabled();
  await enable.click();
  await expect(enable).toBeChecked();
  await page.getByRole("button", { name: "Test tool calls" }).click();
  await expect(page.getByText("Tool call succeeded.")).toBeVisible();
  expect(tools.toSorted()).toEqual(["model-a", "model-pro"]);
  await page.getByRole("combobox", { name: "Quick tasks" }).selectOption("ollama/local/model");
  await expect(dialog).toContainText("Ollama (local/model)");
  await expect(dialog).toContainText("http://127.0.0.1:8456/v1");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("combobox", { name: "Quick tasks" })).toHaveValue("openai/model-a");
  await page.getByRole("combobox", { name: "Quick tasks" }).selectOption("ollama/local/model");
  await dialog.getByRole("button", { name: "Agree and enable" }).click();
  await expect(probe).toBeEnabled();
  expect(writes.at(-1)).toMatchObject({ route: "ollama/local/model", expectedConsentDestination: "http://127.0.0.1:8456/v1" });
  await expect(page.getByText("Tool call succeeded.")).toHaveCount(0);
  await page.getByRole("button", { name: "Delete conversations" }).click();
  const removeDialog = page.getByRole("alertdialog");
  await expect(removeDialog.getByRole("button", { name: "Cancel" })).toBeFocused();
  await removeDialog.getByRole("button", { name: "Cancel" }).click();
  expect(erasures()).toBe(0);
  await page.getByRole("button", { name: "Delete conversations" }).click();
  await removeDialog.getByRole("button", { name: "Delete all conversations" }).click();
  await expect(page.getByText("Conversations deleted from this workspace.")).toBeVisible();
  await expect(enable).toBeChecked();
  await withdraw.click();
  await expect(enable).not.toBeChecked();
  await expect(withdraw).toBeDisabled();
  await expect(probe).toBeDisabled();
  expect(writes.at(-1)).toMatchObject({ enabled: false, acceptedConsentRevision: null });
  expect(erasures()).toBe(1);
});

test("a workspace without connected models can reach model connections and erase its history", async ({ page }) => {
  await open(page, "en", false);
  await expect(page.getByText("No connected model", { exact: true })).toBeVisible();
  await expect(page.getByText(/selected model is unavailable/i)).toHaveCount(0);
  await expect(page.getByRole("switch", { name: "Enable " + ASSISTANT_NAME })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Delete conversations" })).toBeEnabled();
  await page.getByRole("button", { name: "Connect a model" }).click();
  await expect(page.getByRole("tab", { name: "Model connections" })).toHaveAttribute("aria-selected", "true");
});

for (const locale of ["en", "zh"] as const) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`controls and consent fit in ${locale} and ${colorScheme}`, async ({ page, isMobile }, testInfo) => {
      if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
      await page.addInitScript((scheme) => localStorage.setItem("mantine-color-scheme-value", scheme), colorScheme);
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await open(page, locale);
      await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", colorScheme);
      const shotDir = process.env.SETTINGS_SCREENSHOT_DIR;
      const prefix = [testInfo.project.name, locale, colorScheme].join("-");
      const panel = page.locator(".mx-panel").filter({ has: page.getByRole("heading", { name: ASSISTANT_NAME }) });
      await panel.getByRole("button", { name: locale === "en" ? "Delete conversations" : "删除对话", exact: true }).click();
      const confirmation = page.getByRole("alertdialog");
      const confirm = confirmation.getByRole("button", { name: locale === "en" ? "Delete all conversations" : "删除所有对话", exact: true });
      const destructive = colorScheme === "dark" ? "rgb(255, 149, 138)" : "rgb(180, 71, 58)";
      await expect(confirm).toHaveCSS("color", destructive);
      await expect(confirm).toHaveCSS("border-top-color", destructive);
      await expect(confirm).toHaveCSS("border-top-width", "1px");
      await expect(confirm).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
      await confirmation.getByRole("button", { name: locale === "en" ? "Cancel" : "取消", exact: true }).click();
      // Check the opening frame deterministically, even on a busy device.
      await page.addStyleTag({ content: ".mx-tabs ~ * { animation-delay: 60s !important; animation-fill-mode: backwards !important; }" });
      for (const reducedMotion of ["reduce", "no-preference"] as const) {
        await page.emulateMedia({ reducedMotion, colorScheme });
        await expect(panel).toHaveCSS("opacity", "1", { timeout: 1000 });
      }
      expect(await new AxeBuilder({ page }).include(".mx-panel").analyze().then((r) => r.violations)).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      if (isMobile) {
        for (const picker of await panel.getByRole("combobox").all()) {
          expect((await picker.boundingBox())!.height).toBeGreaterThanOrEqual(44);
        }
        const contrast = await panel.locator('.mx-assistant-enable [data-slot="switch"]').evaluate((track) => {
          const lum = (colour: string) => {
            const channels = colour.match(/\d+/g)!.slice(0, 3).map((c) => Number(c) / 255)
              .map((c) => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
            return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
          };
          const style = getComputedStyle(track);
          const outline = lum(style.backgroundColor);
          const ground = lum(getComputedStyle(track.closest(".mx-panel")!).backgroundColor);
          return (Math.max(outline, ground) + 0.05) / (Math.min(outline, ground) + 0.05);
        });
        expect(contrast).toBeGreaterThanOrEqual(3);
      }
      if (shotDir) await page.screenshot({ path: `${shotDir}/${prefix}-settings.png` });
      await panel.getByRole("switch").first().click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toBeVisible();
      await expect(dialog).toHaveCSS("opacity", "1");
      if (isMobile) {
        for (const button of await dialog.getByRole("button").all()) {
          const box = (await button.boundingBox())!;
          expect(box.height).toBeGreaterThanOrEqual(44);
          expect(box.width).toBeGreaterThanOrEqual(44);
        }
      }
      await expect(dialog.getByRole("button", { name: locale === "en" ? "Agree and enable" : "同意并启用" })).toBeInViewport();
      expect(await new AxeBuilder({ page }).include('[role="dialog"]').analyze().then((r) => r.violations)).toEqual([]);
      if (shotDir) await page.screenshot({ path: `${shotDir}/${prefix}-consent.png` });
    });
  }
}


test("choose, reset and test both tiers on one consented connection", async ({ page }) => {
  const { writes, tools } = await open(page, "en", true, { failingModel: "model-max" });
  const quick = page.getByRole("combobox", { name: "Quick tasks" });
  const complex = page.getByRole("combobox", { name: "Complex tasks" });
  const probe = page.getByRole("button", { name: "Test tool calls" });
  await expect(complex.locator("option:checked")).toHaveText("Default · model-pro");
  await expect(complex.getByRole("option")).toHaveText(["Default · model-pro", "model-pro", "model-max"]);

  await complex.selectOption("openai/model-max");
  await expect(complex).toHaveValue("openai/model-max");
  expect(writes.at(-1)).toMatchObject({ route: "openai/model-a", complexRoute: "openai/model-max" });
  await page.getByRole("switch", { name: "Enable " + ASSISTANT_NAME }).click();
  const consent = page.getByRole("dialog");
  await expect(consent).toContainText("OpenAI (model-a, model-max)");
  await consent.getByRole("button", { name: "Agree and enable" }).click();
  await probe.click();
  await expect(page.getByText(/model-max.*could not call a tool/)).toBeVisible();
  expect(tools.toSorted()).toEqual(["model-a", "model-max"]);

  await quick.selectOption("openai/model-pro");
  await expect(quick).toHaveValue("openai/model-pro");
  await expect(complex).toHaveValue("openai/model-max");
  await complex.selectOption("");
  await expect(complex.locator("option:checked")).toHaveText("Default · model-pro");
  expect(writes.at(-1)).toMatchObject({ complexRoute: null });
  await probe.click();
  await expect(page.getByText("Tool call succeeded.")).toBeVisible();
  expect(tools.slice(2)).toEqual(["model-pro"]);

  await quick.selectOption("ollama/local/model");
  await consent.getByRole("button", { name: "Agree and enable" }).click();
  await expect(complex.locator("option:checked")).toHaveText("Default · local/model");
  await expect(complex.getByRole("option")).toHaveText(["Default · local/model", "local/model", "local/second"]);
  await complex.selectOption("ollama/local/second");
  await expect(complex).toHaveValue("ollama/local/second");
  expect(writes.at(-1)).toMatchObject({ complexRoute: "ollama/local/second" });
});

test("both model tiers are visible in the App window", async ({ page, isMobile }) => {
  const preview = process.env.DESKTOP_DEMO_QA_URL;
  test.skip(isMobile || !preview?.startsWith("http://127.0.0.1:"), "Requires a local App window preview.");
  await page.setViewportSize({ width: 900, height: 700 });
  await open(page, "zh", true, { url: new URL("/desktop/settings?tab=assistant", preview!).href });
  await expect(page.getByRole("combobox", { name: "简单任务" })).toHaveValue("openai/model-a");
  await expect(page.getByRole("combobox", { name: "复杂任务" }).locator("option:checked")).toHaveText("默认 · model-pro");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});


function activate(locator: Locator, isMobile: boolean) {
  return isMobile ? locator.tap() : locator.click();
}

const consentedOllama = {
  enabled: true, acceptedDestination: "http://127.0.0.1:8456/v1", acceptedConsentRevision: DISCLOSURE_REVISION,
};

test("the consented complex model can be selected and tested without a quick model", async ({ page }) => {
  const { writes, tools } = await open(page, "en", true, {
    initial: { ...consentedOllama, route: "ollama/local/old-quick", complexRoute: "ollama/local/model" },
  });
  const quick = page.getByRole("combobox", { name: "Quick tasks" });
  const complex = page.getByRole("combobox", { name: "Complex tasks" });
  const probe = page.getByRole("button", { name: "Test tool calls" });
  await expect(quick).toHaveValue("");
  await expect(complex).toBeEnabled();
  await expect(complex).toHaveValue("ollama/local/model");
  await expect(complex.getByRole("option")).toHaveText(["local/model", "local/second"]);
  await expect(page.getByText("The complex model is unavailable.", { exact: true })).toHaveCount(0);
  await probe.click();
  await expect(page.getByText("Tool call succeeded.")).toBeVisible();
  expect(tools).toEqual(["local/model"]);
  await complex.selectOption("ollama/local/second");
  await expect(complex).toHaveValue("ollama/local/second");
  expect(writes.at(-1)).toMatchObject({ complexRoute: "ollama/local/second" });
  await probe.click();
  await expect(page.getByText("Tool call succeeded.")).toBeVisible();
  expect(tools).toEqual(["local/model", "local/second"]);
});

test("an unavailable complex selection survives a quick-model change until reset", async ({ page }) => {
  const { writes, tools } = await open(page, "en", true, {
    freeformOnly: true,
    initial: { ...consentedOllama, route: "ollama/local/old-quick", complexRoute: "ollama/local/old-complex" },
  });
  const quick = page.getByRole("combobox", { name: "Quick tasks" });
  const complex = page.getByRole("combobox", { name: "Complex tasks" });
  const warning = page.getByText("The complex model is unavailable.", { exact: true });
  await expect(warning).toBeVisible();
  await quick.selectOption("ollama/local/model");
  await expect(quick).toHaveValue("ollama/local/model");
  expect(writes.at(-1)).toMatchObject({ route: "ollama/local/model" });
  expect(writes.at(-1)).not.toHaveProperty("complexRoute");
  await expect(warning).toBeVisible();
  await expect(complex.locator("option:checked")).toHaveText("Model unavailable");
  await page.getByRole("button", { name: "Test tool calls" }).click();
  await expect(page.getByText("Tool call succeeded.")).toBeVisible();
  expect(tools).toEqual(["local/model"]);
  await complex.selectOption("");
  await expect(warning).toHaveCount(0);
  expect(writes.at(-1)).toMatchObject({ complexRoute: null });
});

for (const presentation of ["web", "app"] as const) {
  test(`test and save a second freeform model in the ${presentation} surface`, async ({ page, isMobile }) => {
    const preview = process.env.DESKTOP_DEMO_QA_URL;
    test.skip(presentation === "app" && (isMobile || !preview?.startsWith("http://127.0.0.1:")), "Requires a local App window preview.");
    if (presentation === "app") await page.setViewportSize({ width: 900, height: 700 });
    const { registrations, writes } = await open(page, "en", true, {
      url: presentation === "app" ? new URL("/desktop/settings?tab=assistant", preview!).href : undefined,
      failingModel: "local/failing", freeformOnly: true,
      initial: { ...consentedOllama, route: "ollama/local/model" },
    });
    const add = page.getByRole("button", { name: "Add model" });
    const complex = page.getByRole("combobox", { name: "Complex tasks" });
    await expect(complex.getByRole("option")).toHaveText(["Default · local/model", "local/model"]);
    if (isMobile) {
      expect((await add.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      await add.tap();
    } else {
      await add.focus();
      await add.press("Enter");
    }
    const dialog = page.getByRole("dialog", { name: "Add model" });
    const input = dialog.getByRole("textbox", { name: "Model ID" });
    await expect(input).toBeFocused();
    await expect(dialog).toHaveCSS("opacity", "1");
    expect(await new AxeBuilder({ page }).include('[role="dialog"]').analyze().then((result) => result.violations)).toEqual([]);
    await input.fill("local/failing");
    await input.dispatchEvent("keydown", { key: "Enter", isComposing: true });
    expect(registrations).toEqual([]);
    await input.press("Enter");
    await expect(dialog.getByRole("alert")).toHaveText("This model could not call a tool.");
    expect(registrations).toHaveLength(1);
    await input.fill("local/second");
    await activate(dialog.getByRole("button", { name: "Test and save" }), isMobile);
    await expect(dialog).toBeHidden();
    await expect(complex.getByRole("option")).toHaveText(["Default · local/model", "local/model", "local/second"]);
    await expect(complex).toHaveValue("");
    expect(registrations.at(-1)).toEqual({ model: "local/second", expectedRevision: 1 });
    expect(writes).toHaveLength(0);
    await complex.selectOption("ollama/local/second");
    await expect(complex).toHaveValue("ollama/local/second");
    expect(writes.at(-1)).toMatchObject({ complexRoute: "ollama/local/second", expectedRevision: 2 });
  });
}


for (const registrationConflict of [403, 409] as const) {
  test(`registration ${registrationConflict} closes the stale dialog and retries from the refreshed revision`, async ({ page, isMobile }) => {
    const { registrations } = await open(page, "en", true, {
      freeformOnly: true, initial: { ...consentedOllama, route: "ollama/local/model" }, registrationConflict,
    });
    const add = page.getByRole("button", { name: "Add model" });
    const dialog = page.getByRole("dialog", { name: "Add model" });
    const background = page.getByRole("switch", { name: "Write briefs in the background" });
    await expect(background).toBeChecked();
    await activate(add, isMobile);
    await dialog.getByRole("textbox", { name: "Model ID" }).fill("local/second");
    await activate(dialog.getByRole("button", { name: "Test and save" }), isMobile);
    await expect(dialog).toBeHidden();
    await expect(page.getByRole("tabpanel", { name: "MaxAI" }).getByRole("alert")).toContainText("Settings changed. Check the latest settings and try again.");
    await expect(background).not.toBeChecked();
    await activate(add, isMobile);
    await dialog.getByRole("textbox", { name: "Model ID" }).fill("local/second");
    await activate(dialog.getByRole("button", { name: "Test and save" }), isMobile);
    await expect(dialog).toBeHidden();
    await expect(page.getByRole("combobox", {name:"Complex tasks"}).getByRole("option", {name:"local/second"})).toHaveCount(1);
    expect(registrations).toEqual([
      { model: "local/second", expectedRevision: 1 },
      { model: "local/second", expectedRevision: 2 },
    ]);
  });
}
