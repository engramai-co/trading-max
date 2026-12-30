import { expect, test, type Page } from "@playwright/test";
import { backendFixture } from "../tests/loading/fixtures";

const pages = [
  "/",
  "/holdings?view=lookthrough",
  "/analytics",
  "/sectors",
  "/research?ticker=NVDA&view=overview",
  "/review?account=A",
];
const assistantSurfaces = [
  "[data-assistant-trigger]",
  "#mx-assistant-panel",
  ".mx-overview-brief",
  ".mx-digest",
  ".mx-inline-reading",
  ".mx-anchored-reading",
  ".mx-reading-sheet",
  ".mx-review-habits-space",
  ".mx-earnings-brief",
  ".mx-why",
  ".mx-summary-trigger",
].join(", ");
const readyStatus = { ready: true, quickReady: true, code: null, provider: "openai", quickModel: "synthetic", complexModel: "synthetic" };
const dailyReading = {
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
};

test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Requires the synthetic broker preview.");

async function shortcutFor(page: Page) {
  const apple = await page.evaluate(() => /Macintosh|MacIntel|iPhone|iPad|iPod/i.test(navigator.userAgent));
  return apple ? "Meta+j" : "Control+j";
}

test("a workspace keeps MaxAI out of every page and ignores the shortcut until it is shown", async ({ page }) => {
  const assistantRequests: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/backend/assistant/")) assistantRequests.push(path);
  });
  await page.route("**/api/backend/profile", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), assistantEnabled: true } });
  });
  await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: readyStatus }));
  await page.route("**/api/backend/assistant/roles/*/reading", (route) => route.fulfill({
    contentType: "application/x-ndjson", body: JSON.stringify(dailyReading) + "\n",
  }));
  await page.route(/\/api\/backend\/indices(?:\?scope=global|\/global-contribution)$/, (intercept) =>
    intercept.fulfill({ json: backendFixture(new URL(intercept.request().url()), true) }));

  let shortcut: string | undefined;
  for (const path of pages) {
    const profile = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/backend/profile");
    await page.goto(path);
    expect((await (await profile).json()).assistantVisible, path).toBe(false);
    shortcut ??= await shortcutFor(page);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await expect(page.locator("main :is(.mx-loading, [aria-busy=true])")).toHaveCount(0);
    await expect(page.locator(assistantSurfaces), path).toHaveCount(0);
    await expect(page.locator("body"), path).not.toContainText(/✦|MaxAI/);
    await page.keyboard.press(shortcut);
    await expect(page.locator("#mx-assistant-panel"), path).toHaveCount(0);
    expect(page.url(), path).toContain(path.split("?")[0]);
  }
  expect(assistantRequests).toEqual([]);
});

test("one switch in Settings brings back the top bar entry, shortcut and readings", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  let visible = false;
  let enabled = false;
  let settings: Record<string, unknown> | undefined;
  const writes: Record<string, unknown>[] = [];
  await page.route("**/api/backend/profile", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), assistantVisible: visible, assistantEnabled: enabled } });
  });
  await page.route("**/api/backend/settings/assistant", async (route) => {
    settings ??= await (await route.fetch({ method: "GET" })).json();
    if (route.request().method() === "PUT") {
      const change = route.request().postDataJSON();
      writes.push(change);
      visible = change.visible;
      settings = { ...settings, visible, revision: Number(settings!.revision) + 1 };
    }
    await route.fulfill({ json: { ...settings, visible } });
  });
  await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: readyStatus }));
  await page.route("**/api/backend/assistant/roles/daily/reading", (route) => route.fulfill({
    contentType: "application/x-ndjson", body: JSON.stringify(dailyReading) + "\n",
  }));

  await page.goto("/settings?tab=assistant");
  const show = page.getByRole("switch", { name: "Show MaxAI in the interface" });
  await expect(show).not.toBeChecked();
  const trigger = page.locator("[data-assistant-trigger]");
  await expect(trigger).toHaveCount(0);

  await show.click();
  await expect(show).toBeChecked();
  expect(writes).toEqual([expect.objectContaining({ visible: true })]);
  await expect(trigger).toBeVisible();
  await page.keyboard.press(await shortcutFor(page));
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("Enable MaxAI");
  await panel.getByRole("button", { name: "Close sidebar" }).click();
  await expect(panel).toBeHidden();

  enabled = true;
  await page.route(/\/api\/backend\/dashboard\/(?:lens\/overview|history)(?:\?|$)/, (route) =>
    route.fulfill({ json: backendFixture(new URL(route.request().url())) }));
  const profile = page.waitForResponse(response => new URL(response.url()).pathname === "/api/backend/profile");
  await page.goto("/");
  expect(await (await profile).json()).toMatchObject({ assistantVisible: true, assistantEnabled: true });
  await expect(trigger).toBeVisible();
  const digest = page.locator(".mx-digest:not([data-waiting])");
  await digest.locator(".mx-digest-toggle").click();
  await expect(digest).toContainText("External reporting noted the session move.");
});

test("showing MaxAI restores entry and shortcut even while initial profile is still delayed", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  let visible = false;
  let settings: Record<string, unknown> | undefined;
  let profileReads = 0;
  let firstRelease!: () => void;
  let secondRelease!: () => void;
  const firstProfileGate = new Promise<void>((resolve) => { firstRelease = resolve; });
  const secondProfileGate = new Promise<void>((resolve) => { secondRelease = resolve; });
  await page.route("**/api/backend/profile", async (route) => {
    const call = ++profileReads;
    if (call === 1) await firstProfileGate;
    else await secondProfileGate;
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: { ...await response.json(), displayName: "Hydrated workspace", assistantVisible: visible, assistantEnabled: false },
    });
  });
  await page.route("**/api/backend/settings/assistant", async (route) => {
    settings ??= await (await route.fetch({ method: "GET" })).json();
    if (route.request().method() === "PUT") {
      const change = route.request().postDataJSON();
      visible = change.visible;
      settings = { ...settings, visible, revision: Number(settings!.revision) + 1 };
    }
    await route.fulfill({ json: { ...settings, visible } });
  });

  try {
    await page.goto("/settings?tab=assistant", { waitUntil: "domcontentloaded" });
    const show = page.getByRole("switch", { name: "Show MaxAI in the interface" });
    await expect(show).not.toBeChecked();
    const trigger = page.locator("[data-assistant-trigger]");
    await expect(trigger).toHaveCount(0);

    await show.click();
    await expect(show).toBeChecked();
    await expect(trigger).toBeVisible();
    await page.keyboard.press(await shortcutFor(page));
    const panel = page.locator("#mx-assistant-panel");
    await expect(panel).toBeVisible();
    await expect(panel).toContainText("Enable MaxAI");
    await expect.poll(() => profileReads).toBeGreaterThanOrEqual(2);

    const hydrated = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/backend/profile");
    firstRelease();
    secondRelease();
    expect((await (await hydrated).json()).displayName).toBe("Hydrated workspace");
    await expect(page.locator(".mx-topbar-workspace")).toHaveText("Hydrated workspace");
    await expect(trigger).toBeVisible();
  } finally {
    firstRelease();
    secondRelease();
    await page.unrouteAll({ behavior: "ignoreErrors" });
  }
});

test("three rapid saves while initial profile is delayed still hydrate workspace name and account labels", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  let visible = false;
  let settings: Record<string, unknown> | undefined;
  let profileReads = 0;
  let firstRelease!: () => void;
  let secondRelease!: () => void;
  const firstProfileGate = new Promise<void>((resolve) => { firstRelease = resolve; });
  const secondProfileGate = new Promise<void>((resolve) => { secondRelease = resolve; });
  await page.route("**/api/backend/profile", async (route) => {
    const call = ++profileReads;
    if (call === 1) await firstProfileGate;
    else await secondProfileGate;
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: {
        ...await response.json(),
        displayName: "Hydrated workspace",
        accountLabels: { A: "Broker Invest", B: "Broker ISA" },
        assistantVisible: visible,
        assistantEnabled: false,
      },
    });
  });
  await page.route("**/api/backend/settings/assistant", async (route) => {
    settings ??= await (await route.fetch({ method: "GET" })).json();
    if (route.request().method() === "PUT") {
      const change = route.request().postDataJSON();
      visible = change.visible;
      settings = { ...settings, visible, revision: Number(settings!.revision) + 1 };
    }
    await route.fulfill({ json: { ...settings, visible } });
  });

  try {
    await page.goto("/settings?tab=assistant", { waitUntil: "domcontentloaded" });
    const show = page.getByRole("switch", { name: "Show MaxAI in the interface" });
    await expect(show).not.toBeChecked();

    await show.click();
    await expect(show).toBeChecked();
    await show.click();
    await expect(show).not.toBeChecked();
    await show.click();
    await expect(show).toBeChecked();

    const trigger = page.locator("[data-assistant-trigger]");
    await expect(trigger).toBeVisible();
    await expect.poll(() => profileReads).toBe(2);

    const hydrated = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/backend/profile");
    firstRelease();
    secondRelease();
    expect((await (await hydrated).json()).displayName).toBe("Hydrated workspace");
    await expect(page.locator(".mx-topbar-workspace")).toHaveText("Hydrated workspace");

    await page.getByRole("link", { name: isMobile ? "Home" : "Overview", exact: true }).click();
    await expect(trigger).toBeVisible();
    await page.getByRole("combobox", { name: "Portfolio account" }).click();
    await expect(page.getByRole("option", { name: "Broker Invest" })).toBeVisible();
    await expect(page.getByRole("option", { name: "Broker ISA" })).toBeVisible();
  } finally {
    firstRelease();
    secondRelease();
    await page.unrouteAll({ behavior: "ignoreErrors" });
  }
});

for (const profileMode of ["delayed", "failed"] as const) {
  test(`cross-tab hide collapses entry, shortcut and panel immediately when profile refresh is ${profileMode}`, async ({ page, context, isMobile }) => {
    await context.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    let visible = true;
    let settings: Record<string, unknown> | undefined;
    let releaseProfile!: () => void;
    const profileGate = new Promise<void>((resolve) => { releaseProfile = resolve; });
    await page.route("**/api/backend/profile", async (route) => {
      if (!visible) {
        if (profileMode === "delayed") await profileGate;
        else return route.fulfill({ status: 500, json: {} });
      }
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), assistantVisible: visible, assistantEnabled: true } });
    });
    await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: readyStatus }));
    await page.route("**/api/backend/assistant/roles/daily/reading", (route) => route.fulfill({
      contentType: "application/x-ndjson", body: JSON.stringify(dailyReading) + "\n",
    }));

    await page.goto("/");
    const trigger = page.locator("[data-assistant-trigger]");
    await trigger.click();
    const panel = page.locator("#mx-assistant-panel");
    await expect(panel).toBeVisible();
    if (isMobile) {
      await expect(panel).toHaveAttribute("role", "dialog");
      await expect(page.locator(".mx-assistant-backdrop")).toBeVisible();
    }

    const other = await context.newPage();
    await other.route("**/api/backend/profile", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), assistantVisible: visible, assistantEnabled: true } });
    });
    await other.route("**/api/backend/settings/assistant", async (route) => {
      settings ??= await (await route.fetch({ method: "GET" })).json();
      if (route.request().method() === "PUT") {
        const change = route.request().postDataJSON();
        visible = change.visible;
        settings = { ...settings, visible, revision: Number(settings!.revision) + 1 };
      }
      await route.fulfill({ json: { ...settings, visible } });
    });

    const shortcut = await shortcutFor(page);
    try {
      await other.goto("/settings?tab=assistant");
      const profileRequest = page.waitForRequest((request) => !visible && new URL(request.url()).pathname === "/api/backend/profile");
      await other.getByRole("switch", { name: "Show MaxAI in the interface" }).click();
      await profileRequest;
      await page.bringToFront();

      await expect(panel).toHaveCount(0);
      await expect(trigger).toHaveCount(0);
      await expect(page.locator(".mx-assistant-backdrop")).toHaveCount(0);
      await expect(page.locator(".mx-content")).not.toHaveAttribute("inert", "");
      await page.keyboard.press(shortcut);
      await expect(panel).toHaveCount(0);

      releaseProfile();
      await page.waitForTimeout(100);
      await expect(panel).toHaveCount(0);
      await expect(trigger).toHaveCount(0);
      await page.keyboard.press(shortcut);
      await expect(panel).toHaveCount(0);
    } finally {
      releaseProfile();
      await page.unrouteAll({ behavior: "ignoreErrors" });
      await other.unrouteAll({ behavior: "ignoreErrors" });
      await other.close();
    }
  });
}

for (const notificationMode of ["settings", "legacy"] as const) {
  test(`cross-tab hide updates the Settings switch and revision when profile refresh fails (${notificationMode})`, async ({ page, context }) => {
    await context.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    let visible = true;
    let failProfile = false;
    let settings: Record<string, unknown> | undefined;
    const writes: Record<string, unknown>[] = [];
    const handleSettings = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      settings ??= { ...(await (await route.fetch({ method: "GET" })).json()), visible: true, enabled: true, revision: 5 };
      if (route.request().method() === "PUT") {
        const change = route.request().postDataJSON();
        writes.push(change);
        if (change.expectedRevision !== settings!.revision) {
          return route.fulfill({ status: 409, json: { detail: { code: "assistant_settings_changed" } } });
        }
        visible = Boolean(change.visible);
        settings = { ...settings, visible, revision: Number(settings!.revision) + 1 };
      }
      await route.fulfill({ json: { ...settings, visible } });
    };
    await page.route("**/api/backend/profile", async (route) => {
      if (failProfile) return route.fulfill({ status: 500, json: {} });
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), assistantVisible: visible, assistantEnabled: true } });
    });
    await page.route("**/api/backend/settings/assistant", handleSettings);
    await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: readyStatus }));

    await page.goto("/settings?tab=assistant");
    const show = page.getByRole("switch", { name: "Show MaxAI in the interface" });
    await expect(show).toBeChecked();
    const trigger = page.locator("[data-assistant-trigger]");
    await trigger.click();
    const panel = page.locator("#mx-assistant-panel");
    await expect(panel).toBeVisible();

    const other = await context.newPage();
    await other.route("**/api/backend/profile", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), assistantVisible: visible, assistantEnabled: true } });
    });
    await other.route("**/api/backend/settings/assistant", handleSettings);

    try {
      failProfile = true;
      const failedProfile = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/backend/profile" && response.status() === 500);
      if (notificationMode === "settings") {
        await other.goto("/settings?tab=assistant");
        await other.getByRole("switch", { name: "Show MaxAI in the interface" }).click();
      } else {
        visible = false;
        settings = { ...settings!, visible: false, revision: 6 };
        await other.route("**/legacy-notifier", (route) => route.fulfill({ contentType: "text/html", body: "<title>Legacy</title>" }));
        await other.goto("/legacy-notifier");
        const settingsRefetch = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/backend/settings/assistant" && response.status() === 200);
        await other.evaluate(() => localStorage.setItem("trading_max-assistant-settings-revision", JSON.stringify({ revision: 6, visible: false })));
        await settingsRefetch;
      }
      await failedProfile;
      await page.bringToFront();

      await expect(panel).toHaveCount(0);
      await expect(trigger).toHaveCount(0);
      await expect(show).not.toBeChecked();

      await show.click();
      await expect(show).toBeChecked();
      expect(writes.at(-1)).toMatchObject({ expectedRevision: 6, visible: true });
    } finally {
      await page.unrouteAll({ behavior: "ignoreErrors" });
      await other.unrouteAll({ behavior: "ignoreErrors" });
      await other.close();
    }
  });
}

test("hiding MaxAI clears consumed card handoffs across pages", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  let visible = true;
  let settings: Record<string, unknown> | undefined;
  const chatContexts: Record<string, unknown>[] = [];
  await page.route("**/api/backend/profile", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), assistantVisible: visible, assistantEnabled: true } });
  });
  await page.route("**/api/backend/settings/assistant", async (route) => {
    settings ??= await (await route.fetch({ method: "GET" })).json();
    if (route.request().method() === "PUT") {
      const change = route.request().postDataJSON();
      visible = change.visible;
      settings = { ...settings, visible, revision: Number(settings!.revision) + 1 };
    }
    await route.fulfill({
      json: {
        ...settings,
        visible,
        enabled: true,
        acceptedConsentRevision: settings!.consentRevision,
      },
    });
  });
  await page.route("**/api/backend/assistant/status", (route) => route.fulfill({ json: readyStatus }));
  await page.route("**/api/backend/assistant/roles/daily/reading", (route) => route.fulfill({
    contentType: "application/x-ndjson", body: JSON.stringify(dailyReading) + "\n",
  }));
  await page.route("**/api/backend/assistant/roles/attribution/reading", (route) => route.fulfill({
    contentType: "application/x-ndjson",
    body: JSON.stringify({ ...dailyReading, reading: { ...dailyReading.reading, role: "attribution" } }) + "\n",
  }));
  await page.route("**/api/backend/assistant/chat*", async (route) => {
    chatContexts.push(route.request().postDataJSON().context);
    await route.fulfill({ status: 429, json: { detail: { code: "provider_rate_limited" } } });
  });

  await page.goto("/");
  const digest = page.locator(".mx-digest:not([data-waiting])");
  await digest.locator(".mx-digest-toggle").click();
  await digest.locator(".mx-reading-actions button").first().click();

  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.locator(".mx-assistant-composer textarea");
  await expect(composer).toHaveValue("How did the portfolio compare with VOO?");
  await composer.press("Enter");
  await expect(panel.locator(".mx-turn-assistant").last()).toHaveAttribute("data-turn-status", "rate_limited");
  if (isMobile) await panel.getByRole("button", { name: "Close sidebar" }).click();

  if (isMobile) {
    await page.getByRole("button", { name: "More", exact: true }).click();
    await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
  } else {
    await page.getByRole("link", { name: "Settings", exact: true }).click();
  }
  await page.getByRole("tab", { name: "MaxAI", exact: true }).click();
  const show = page.getByRole("switch", { name: "Show MaxAI in the interface" });
  await show.click();
  await expect(show).not.toBeChecked();
  await show.click();
  await expect(show).toBeChecked();

  await page.getByRole("link", { name: isMobile ? "Returns" : "Performance", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(/Performance|Returns/);
  await page.keyboard.press(await shortcutFor(page));
  await expect(panel).toBeVisible();
  await expect(composer).toHaveValue("");
  await composer.fill("What changed on Performance?");
  await composer.press("Enter");
  await expect.poll(() => chatContexts.length).toBe(2);
  expect(chatContexts[1]).toMatchObject({ page: "analytics" });
  expect(chatContexts[1]).not.toMatchObject({ role: "daily" });
  if (isMobile) await panel.getByRole("button", { name: "Close sidebar" }).click();

  await page.getByRole("link", { name: isMobile ? "Home" : "Overview", exact: true }).click();
  await digest.locator(".mx-reading-actions button").nth(1).click();
  await expect(composer).toHaveValue("Which holdings had the largest impact?");
});
