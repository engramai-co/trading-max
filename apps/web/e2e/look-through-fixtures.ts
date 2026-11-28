import { expect, type Page } from "@playwright/test";

// Sixty synthetic companies: forty in the United States, so a phone filter still spans two 25-row pages.
export const positions = Array.from({ length: 60 }, (_, i) => ({
  entityId: `synthetic-${i + 1}`,
  ticker: `SYN${String(i + 1).padStart(2, "0")}`,
  name: `Synthetic Holding ${i + 1}`,
  country: i % 3 === 0 ? "United Kingdom" : "United States",
  valueGbp: 1000 - i * 10,
  allocationPct: (1000 - i * 10) / 50000,
  directValueGbp: i % 2 ? 0 : 1000 - i * 10,
  indirectValueGbp: i % 2 ? 1000 - i * 10 : 0,
  gics: { sectorName: i % 2 ? "Information Technology" : "Financials" },
  etfContributors: [],
}));

export async function openLookThrough(
  page: Page,
  locale: "zh" | "en" = "en",
  state: { runId: string; brokerAsOf: string; unavailable?: boolean } = {
    runId: "synthetic-lookthrough", brokerAsOf: "2026-11-04T15:00:00Z",
  },
  customPositions = positions,
  sources: Array<{ ticker: string; issuer: string; asOf?: string }> = [],
) {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript((value) => localStorage.setItem("trading_max-locale", value), locale);
  // No write leaves the page.
  await page.route("**/*", (route) => route.request().method() === "GET" ? route.fallback() : route.abort());
  // Every backend request is answered here, so no real service is reached.
  await page.route("**/api/backend/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/health")) return route.fulfill({ json: {
      service: "trading_max-api", status: "ok", latestRunId: state.runId,
    } });
    if (path.endsWith("/dashboard/lens/holdings-lookthrough")) return route.fulfill(state.unavailable ? { status: 503, json: {} } : { json: {
      runId: state.runId, lookthrough: {
        brokerAsOf: state.brokerAsOf,
        available: true, positions: customPositions, underlyingCount: customPositions.length, sources,
        countryAllocation: [], industryAllocation: [], gicsSubIndustryAllocation: [],
        lookthroughCoveragePct: sources.length ? 0.9 : 1, gicsCoveragePct: sources.length ? 0.8 : 1, etfValueGbp: 30000,
        lookthroughValueGbp: 45000, investedValueGbp: sources.length ? 50000 : undefined,
        gicsClassifiedValueGbp: 32000, gicsEligibleValueGbp: 40000,
      },
    } });
    if (path.endsWith("/analysis")) return route.fulfill({ status: 404, json: {} });
    return route.fulfill({ json: path.endsWith("/profile") ? { accountLabels: {} } : {} });
  });
  await page.route("**/api/company-logo/**", (route) => route.fulfill({ status: 204 }));
  await page.goto("/holdings?view=lookthrough");
  await expect(page.getByRole("button", { name: new RegExp(customPositions[0].ticker) }).first()).toBeVisible();
}

export const largePositions = Array.from({ length: 5100 }, (_, i) => ({
  entityId: `large-${i + 1}`,
  ticker: `L${String(i + 1).padStart(4, "0")}`,
  name: i === 0 ? "Zeta Holding 1" : i === 5099 ? "Alpha Holding 5100" : `Synthetic Holding ${i + 1}`,
  country: i % 3 === 0 ? "United Kingdom" : "United States",
  valueGbp: 10000 - i,
  allocationPct: (10000 - i) / 25000000,
  directValueGbp: i % 2 ? 0 : 10000 - i,
  indirectValueGbp: i % 2 ? 10000 - i : 0,
  gics: { sectorName: i % 2 ? "Information Technology" : "Financials" },
  etfContributors: [],
}));
