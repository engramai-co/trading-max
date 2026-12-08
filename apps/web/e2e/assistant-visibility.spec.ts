import { expect, test, type Page } from "@playwright/test";

const pages = [
  "/",
  "/holdings?view=lookthrough",
  "/analytics",
  "/sectors",
  "/research?ticker=NVDA&view=overview",
  "/review?account=A",
  "/health",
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
const readyStatus = { ready: true, quickReady: true, code: null, provider: "openai", model: "synthetic", quickModel: "synthetic", complexModel: "synthetic" };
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
  await page.goto("/");
  await expect(trigger).toBeVisible();
  const digest = page.locator(".mx-digest:not([data-waiting])");
  await digest.locator(".mx-digest-toggle").click();
  await expect(digest).toContainText("External reporting noted the session move.");
});
