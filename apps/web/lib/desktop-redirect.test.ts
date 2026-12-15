import { describe, expect, it } from "vitest";
import { desktopRedirectTarget } from "./desktop-redirect";

describe("desktop compatibility redirects", () => {
  it("redirects retired desktop paths to their web counterparts while preserving query parameters", () => {
    expect(desktopRedirectTarget(undefined, {})).toBe("/");
    expect(desktopRedirectTarget([], { range: "1M", scope: "isa" })).toBe("/?range=1M&scope=isa");
    expect(desktopRedirectTarget(["holdings"], { view: "lookthrough" })).toBe("/holdings?view=lookthrough");
    expect(desktopRedirectTarget(["analytics"], { view: "returns", range: "3M" })).toBe("/analytics?view=returns&range=3M");
    expect(desktopRedirectTarget(["sectors"], { market: "eu" })).toBe("/sectors?market=eu");
    expect(desktopRedirectTarget(["research"], { ticker: "NVDA", view: "ledger" })).toBe("/research?ticker=NVDA&view=ledger");
    expect(desktopRedirectTarget(["review"], { account: "B" })).toBe("/review?account=B");
    expect(desktopRedirectTarget(["settings"], { tab: "models" })).toBe("/settings?tab=models");
    expect(desktopRedirectTarget(["activity"], {})).toBe("/settings?tab=accounts");
    expect(desktopRedirectTarget(["activity"], { scope: "cfd" })).toBe("/settings?scope=cfd&tab=accounts");
    expect(desktopRedirectTarget(["imports"], {})).toBe("/settings?tab=accounts");
    expect(desktopRedirectTarget(["imports"], { tab: "preferences" })).toBe("/settings?tab=preferences");
    expect(desktopRedirectTarget(["account-analysis"], {})).toBe("/review?account=A");
    expect(desktopRedirectTarget(["account-analysis"], { account: "B", reviewView: "decisions" })).toBe("/review?account=B");
    expect(desktopRedirectTarget(["holdings"], { tag: ["a", "b"] })).toBe("/holdings?tag=a&tag=b");
  });

  it("returns null for unknown or nested desktop paths", () => {
    expect(desktopRedirectTarget(["this-page-does-not-exist"])).toBeNull();
    expect(desktopRedirectTarget(["holdings", "extra"])).toBeNull();
  });
});
