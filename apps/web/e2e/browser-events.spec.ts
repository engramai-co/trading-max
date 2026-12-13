import { expect, test } from "@playwright/test";

test("a script failure sends only bounded fields and offline reporting leaves navigation usable", async ({ page }) => {
  await page.goto("/settings?source=synthetic-private");
  const sent = page.waitForResponse((res) =>
    res.url().endsWith("/api/backend/browser-events") &&
    res.request().postDataJSON()?.code === "script_error",
  );
  await page.evaluate(() => {
    window.dispatchEvent(new ErrorEvent("error", { message: "synthetic-private" }));
  });
  const response = await sent;
  expect(response.status()).toBe(204);
  expect(response.headers()["x-request-id"]).toMatch(/^[0-9a-f]{32}$/);
  expect(response.request().headers().referer).toBeUndefined();
  expect(response.request().postDataJSON()).toEqual({
    code: "script_error",
    route: "/settings",
    value: expect.any(Number),
    version: expect.stringMatching(/^\d+\.\d+\.\d+$/),
  });
  await page.route("**/api/backend/browser-events", (route) => route.abort());
  const blocked = page.waitForEvent("requestfailed", {
    predicate: (req) => req.url().endsWith("/api/backend/browser-events"),
  });
  await page.evaluate(() => window.dispatchEvent(new Event("unhandledrejection")));
  await blocked;
  await page.goto("/holdings");
  await expect(page.locator("main").first()).toBeVisible();
});
