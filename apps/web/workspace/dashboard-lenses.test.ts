import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchDashboardLens } from "./dashboard-lenses";
import { ApiError, isReadTimeout } from "./data";

afterEach(() => vi.unstubAllGlobals());

const overview = {
  view: "overview", runId: "synthetic-overview", generatedAt: "2026-11-20T12:00:00Z",
  brokerAsOf: "", researchAsOf: "",
};

describe("fetchDashboardLens", () => {
  it("preserves the selected account, range and snapshot without URLSearchParams.size", async () => {
    class LegacyParams extends URLSearchParams {}
    Object.defineProperty(LegacyParams.prototype, "size", { value: undefined });
    vi.stubGlobal("URLSearchParams", LegacyParams);
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json(overview)));
    vi.stubGlobal("fetch", fetch);

    await fetchDashboardLens("account-analysis", "B", { detail: "summary" });
    await fetchDashboardLens("analytics", undefined, { range: "3M", scope: "isa" });
    await fetchDashboardLens("overview", undefined, { scope: "isa" }, undefined, overview.runId);
    await fetchDashboardLens("overview");

    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      "/api/backend/dashboard/lens/account-analysis?account=B&detail=summary",
      "/api/backend/dashboard/lens/analytics?range=3M&scope=isa",
      "/api/backend/dashboard/lens/overview?runId=synthetic-overview&scope=isa",
      "/api/backend/dashboard/lens/overview",
    ]);
  });

  it.each(["overview", "holdings-positions"] as const)("requests nullable weights for %s", async (view) => {
    const fetch = vi.fn().mockResolvedValue(Response.json({ ...overview, view }));
    vi.stubGlobal("fetch", fetch);
    await fetchDashboardLens(view);
    expect(fetch.mock.calls[0][1].headers["X-Trading-Max-Lens"]).toBe("2");
  });

  it("distinguishes a missing account from an expired publication", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      Response.json({ detail: { code: "account_unavailable" } }, { status: 404 }),
    ));
    await expect(fetchDashboardLens("holdings-positions", "B", { detail: "summary" }, undefined, "older"))
      .rejects.toMatchObject({ status: 404, code: "account_unavailable" });
  });

  it.each([408, 504])("preserves HTTP %d on ApiError so read timeouts are recognized", async (status) => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "Timed out" }), { status })),
    );
    let caught: unknown;
    try {
      await fetchDashboardLens("overview", undefined, { detail: "summary" });
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).status).toBe(status);
    expect(isReadTimeout(caught)).toBe(true);
  });

  it("preserves non-timeout HTTP errors without classifying them as timeouts", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "Unavailable" }), { status: 503 })),
    );
    let caught: unknown;
    try {
      await fetchDashboardLens("overview");
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).status).toBe(503);
    expect(isReadTimeout(caught)).toBe(false);
  });

  it("rejects mismatched cited publications", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(Response.json({ runId: "other-run" })),
    );
    await expect(
      fetchDashboardLens("overview", "A", { detail: "summary" }, undefined, "cited-run"),
    ).rejects.toThrow("Cited publication unavailable");
  });

  it.each(["view", "generatedAt", "researchAsOf"] as const)("rejects an Overview payload missing %s", async (field) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ ...overview, [field]: undefined })));
    await expect(fetchDashboardLens("overview")).rejects.toThrow("Invalid Overview snapshot");
  });

  it.each(["brokerAsOf", "generatedAt", "researchAsOf"] as const)("rejects an invalid Overview %s", async (field) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ ...overview, [field]: "not-a-timestamp" })));
    await expect(fetchDashboardLens("overview")).rejects.toThrow("Invalid Overview snapshot");
  });

  it.each(["dayChangeClosedOn", "dayChangeDate"] as const)("rejects a non-string holding %s", async (field) => {
    const holding = { account: "A", ticker: "SYN", name: "Synthetic holding", [field]: 42 };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ ...overview, holdings: [holding] })));
    await expect(fetchDashboardLens("overview")).rejects.toThrow("Invalid Overview snapshot");
  });

  it("accepts empty source times and omitted default collections", async () => {
    const empty = { ...overview, generatedAt: "" };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(empty)));
    await expect(fetchDashboardLens("overview")).resolves.toEqual(empty);
  });
});
