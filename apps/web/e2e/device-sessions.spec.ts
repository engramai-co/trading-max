import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer, type AddressInfo } from "node:net";
import { devices, expect, test, type Page } from "@playwright/test";
import { snapshotCacheStorageKey } from "../lib/snapshot-cache";

const sessions = "/api/backend/device-sessions";
const profile = "/api/backend/profile";
const draft = "tm-research-note-draft:TEST:new";

async function deviceCookie(page: Page) {
  const { origin, port } = new URL(page.url());
  return (await page.context().cookies(origin)).find(cookie => cookie.name === "tm-device-" + port);
}

async function expectCachedData(page: Page) {
  expect(await page.evaluate(key => localStorage.getItem(key)?.includes("dashboard-lens"), snapshotCacheStorageKey)).toBe(true);
  expect(await page.evaluate(key => sessionStorage.getItem(key), draft)).toBe("draft");
}

async function openDevice(page: Page, origin: string) {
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

for (const revokeWhileOffline of [false, true]) test(
  revokeWhileOffline ? "an offline browser keeps its cached data until it reconnects and confirms revocation"
    : "a browser reconnects with the same session and keeps its data until the other device revokes it",
  { tag: "@critical" }, async ({ page, context, browser, request, isMobile }) => {
  test.skip(!process.env.CI_PREVIEW || process.env.PORTFOLIO_BACKEND_URL !== "http://127.0.0.1:8791", "Requires the offline CI preview.");
  test.slow();
  const reserve = createServer().listen(0, "127.0.0.1");
  await once(reserve, "listening");
  const port = String((reserve.address() as AddressInfo).port);
  const origin = "http://127.0.0.1:" + port;
  await new Promise<void>(resolve => reserve.close(() => resolve()));
  const server = spawn(process.execPath, [".next/standalone/server.js"], {
    stdio: ["ignore", "pipe", "inherit"],
    env: {
      NODE_ENV: "production",
      HOSTNAME: "127.0.0.1", PORT: port, TRADING_MAX_WEB_SESSIONS: "1", TRADING_MAX_BROKER_PREVIEW: "1",
      PORTFOLIO_BACKEND_URL: process.env.PORTFOLIO_BACKEND_URL, NEXT_TELEMETRY_DISABLED: "1",
    },
  });
  const closed = once(server, "close").catch(() => undefined);
  let output = "";
  server.stdout.on("data", chunk => { output += chunk; });
  let other: Page | undefined;
  try {
    await expect.poll(async () => {
      if (!server.pid || server.exitCode !== null || server.signalCode !== null) throw new Error("Session preview exited");
      if (!output.includes(origin)) return 0;
      return request.get(origin + profile, { timeout: 2_000 }).then(r => r.status(), () => 0);
    }).toBe(401);
    other = await browser.newPage(isMobile ? devices["Desktop Safari"] : devices["iPhone 15 Pro"]);
    const otherId = await openDevice(other, origin);
    const currentId = await openDevice(page, origin);
    expect(currentId).not.toBe(otherId);
    await context.setOffline(true);
    if (revokeWhileOffline) expect(await revoke(other, currentId)).toBe(204);
    const failed = await page.evaluate(path => fetch(path, { cache: "no-store" })
      .then(() => false, error => error instanceof TypeError), sessions);
    expect(failed).toBe(true);
    expect(Boolean(await deviceCookie(page))).toBe(true);
    await expectCachedData(page);
    const expectEnded = () => expect(page.getByRole("main").getByRole("alert")).toHaveText(/会话已结束|session has ended/, { timeout: 30_000 });
    const [check] = await Promise.all([
      page.waitForResponse(origin + sessions, { timeout: 30_000 }),
      context.setOffline(false),
      revokeWhileOffline ? expectEnded() : undefined,
    ]);
    expect(check.request().method()).toBe("GET");
    if (revokeWhileOffline) {
      expect(check.status()).toBe(401);
    } else {
      expect(check.status()).toBe(200);
      expect((await check.json()).currentId).toBe(currentId);
      await expectCachedData(page);
      expect(await revoke(other, currentId)).toBe(204);
      expect(await revoke(page, otherId)).toBe(401);
      await expectEnded();
    }
    await expect.poll(() => page.evaluate(key => localStorage.getItem(key) === null, snapshotCacheStorageKey)).toBe(true);
    expect(await page.evaluate(key => sessionStorage.getItem(key), draft)).toBeNull();
    expect(Boolean(await deviceCookie(page))).toBe(false);
    expect(await other.evaluate(path => fetch(path).then(r => r.status), profile)).toBe(200);
    expect(await other.evaluate(path => fetch(path).then(r => r.json()).then(data => data.currentId), sessions)).toBe(otherId);
    await expectCachedData(other);
    expect(await revoke(other, otherId)).toBe(204);
  } finally {
    try {
      await other?.context().close();
    } finally {
      server.kill();
      const force = setTimeout(() => server.kill("SIGKILL"), 2_000);
      await closed;
      clearTimeout(force);
    }
  }
});
