import { expect, test } from "@playwright/test";
import type { ConnectedAIAction, ConnectedAIStatus } from "../lib/connected-ai";
import { requireLocalWorkstation } from "./local-workstation";

test("Connected AI handles a blocked popup, checks approval and confirms disconnection", async ({ page, context, request, baseURL }) => {
  test.skip(!baseURL, "Requires a synthetic local preview.");
  await requireLocalWorkstation(request);
  const origin = new URL(baseURL!).origin;
  await context.route((url) => url.origin !== origin, (route) => route.abort());
  await page.addInitScript(() => {
    localStorage.setItem("trading_max-locale", "en");
    window.open = () => {
      document.documentElement.dataset.popupBlocked = "true";
      return null;
    };
  });

  const disconnected: ConnectedAIStatus = {
    state: "disconnected", since: "2026-12-15T09:00:00Z", userCode: null, verificationUrl: null, error: null, agents: null,
  };
  const connected: ConnectedAIStatus = {
    ...disconnected, state: "connected", agents: [{ name: "Muse", disclosure: "ratios" }],
  };
  const approval = "https://connect.tradingmax.engramai.co/device?code=TEST-1234";
  const responses: Record<ConnectedAIAction, ConnectedAIStatus> = {
    connect: { ...disconnected, state: "awaiting_approval", userCode: "TEST-1234", verificationUrl: approval },
    cancel: disconnected,
    pause: { ...disconnected, state: "paused" },
    resume: connected,
    disconnect: disconnected,
  };
  let status = disconnected;
  const actions: ConnectedAIAction[] = [];
  await page.route("**/api/backend/settings/connected-ai", (route) => {
    const req = route.request();
    if (req.method() === "POST") {
      const action: ConnectedAIAction = req.postDataJSON().action;
      actions.push(action);
      status = responses[action];
    } else expect(req.method()).toBe("GET");
    return route.fulfill({ json: status });
  });

  await page.goto("/settings?tab=connected-ai");
  const panel = page.getByRole("tabpanel", { name: "Connected AI" });
  const button = (name: string) => panel.getByRole("button", { name, exact: true });
  await button("Connect").click();
  await expect(page.locator("html")).toHaveAttribute("data-popup-blocked", "true");
  await expect(panel.getByText("TEST-1234", { exact: true })).toBeVisible();
  await expect(panel.getByRole("link", { name: "Open approval page" })).toHaveAttribute("href", approval);
  status = connected;
  await button("Check status").click();
  await expect(panel.getByText("Online", { exact: true })).toBeVisible();
  await expect(panel.getByRole("listitem")).toContainText("Muse");
  await expect(panel.getByText("TEST-1234")).toHaveCount(0);
  await button("Pause").click();
  await expect(panel.getByText("Paused", { exact: true })).toBeVisible();
  await button("Resume").click();
  await expect(panel.getByText("Online", { exact: true })).toBeVisible();

  const dialog = page.getByRole("alertdialog", { name: "Disconnect Max Connect?" });
  await button("Disconnect").click();
  await dialog.getByRole("button", { name: "Keep connection" }).click();
  await expect(dialog).toBeHidden();
  expect(actions).toEqual(["connect", "pause", "resume"]);
  await button("Disconnect").click();
  await dialog.getByRole("button", { name: "Disconnect", exact: true }).click();
  await expect(button("Connect")).toBeEnabled();
  expect(actions).toEqual(["connect", "pause", "resume", "disconnect"]);
});
