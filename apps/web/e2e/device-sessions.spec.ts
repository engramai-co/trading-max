import { spawn } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";
import { snapshotCacheStorageKey } from "../lib/snapshot-cache";

const port = "5791";
const origin = "http://127.0.0.1:" + port;
const sessions = "/api/backend/device-sessions";
const profile = "/api/backend/profile";
const draft = "tm-research-note-draft:TEST:new";

async function deviceCookie(page: Page) {
  return (await page.context().cookies(origin)).find(cookie => cookie.name === "tm-device-" + port);
}

async function openDevice(page: Page) {
  await page.bringToFront();
  const listing = page.waitForResponse(r => r.url() === origin + sessions && r.request().method() === "GET");
  await page.goto(origin);
  const { currentId } = await (await listing).json() as { currentId: string };
  expect(currentId).toBeTruthy();
  const cookie = await deviceCookie(page);
  expect(cookie?.httpOnly && cookie.sameSite === "Strict").toBe(true);
  expect(await page.evaluate(path => fetch(path).then(r => r.status), profile)).toBe(200);
  await expect.poll(() => page.evaluate(key => localStorage.getItem(key)?.includes("dashboard-lens"), snapshotCacheStorageKey)).toBe(true);
  await page.evaluate(key => sessionStorage.setItem(key, "draft"), draft);
  return currentId;
}

function revoke(page: Page, id: string) {
  return page.evaluate(path => fetch(path, { method: "DELETE" }).then(r => r.status), sessions + "/" + id);
}

test.use({ trace: "off" });

test("two browsers enroll silently and only the revoked browser loses its cached data", { tag: "@critical" }, async ({ page, browser, request }) => {
  test.skip(!process.env.CI_PREVIEW || process.env.PORTFOLIO_BACKEND_URL !== "http://127.0.0.1:8791", "Requires the offline CI preview.");
  test.slow();
  const other = await browser.newPage();
  const server = spawn(process.execPath, [".next/standalone/server.js"], {
    env: {
      NODE_ENV: "production",
      HOSTNAME: "127.0.0.1", PORT: port, TRADING_MAX_WEB_SESSIONS: "1", TRADING_MAX_BROKER_PREVIEW: "1",
      PORTFOLIO_BACKEND_URL: process.env.PORTFOLIO_BACKEND_URL, NEXT_TELEMETRY_DISABLED: "1",
    },
  });
  try {
    await expect.poll(() => request.get(origin + profile).then(r => r.status(), () => 0)).toBe(401);
    const otherId = await openDevice(other);
    const currentId = await openDevice(page);
    expect(currentId).not.toBe(otherId);
    expect(await revoke(other, currentId)).toBe(204);
    expect(await revoke(page, otherId)).toBe(401);
    await expect(page.getByRole("alert")).toHaveText(/会话已结束|session has ended/, { timeout: 30_000 });
    await expect.poll(() => page.evaluate(key => localStorage.getItem(key) === null, snapshotCacheStorageKey)).toBe(true);
    expect(await page.evaluate(key => sessionStorage.getItem(key), draft)).toBeNull();
    expect(Boolean(await deviceCookie(page))).toBe(false);
    expect(await other.evaluate(path => fetch(path).then(r => r.status), profile)).toBe(200);
    expect(await other.evaluate(key => localStorage.getItem(key)?.includes("dashboard-lens"), snapshotCacheStorageKey)).toBe(true);
    expect(await other.evaluate(key => sessionStorage.getItem(key), draft)).toBe("draft");
    expect(await revoke(other, otherId)).toBe(204);
  } finally {
    server.kill();
    await other.close();
  }
});
