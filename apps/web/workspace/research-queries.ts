import type { operations } from "@/lib/api-schema";
import { researchLensKey } from "@/lib/dashboard-query";
import type { ResearchLensSnapshot, ResearchPriceSeries } from "@/lib/types";
import { queryOptions } from "@tanstack/react-query";
import { previousForIdentity } from "./loading-state";
import { isReadTimeout, readApi } from "@/workspace/data";

export function researchLensQuery(
  ticker: string,
  view: string,
  revision?: string | null,
  detail = "full",
  preview = false,
  priority?: RequestInit["priority"],
) {
  return queryOptions({
    queryKey: preview ? [...researchLensKey(ticker, view, detail, revision), "preview"] : researchLensKey(ticker, view, detail, revision),
    queryFn: ({ signal }) => readApi<ResearchLensSnapshot>(
      `/research/${encodeURIComponent(ticker)}/lens/${view}?limit=30&detail=${detail}${preview ? "&preview=true" : ""}${revision ? "&revision=" + encodeURIComponent(revision) : ""}`,
      signal,
      priority,
    ),
    staleTime: view === "technical" && detail === "seasonality" && revision ? Infinity : 60_000,
    retry: (count, error) => count < 1 && !isReadTimeout(error),
    // A refresh can retain the same security, lens, detail and access tier.
    placeholderData: (previous, query) =>
      query?.queryKey[2] === view && query.queryKey[3] === detail && (query.queryKey[5] === "preview") === preview
        ? previousForIdentity(previous, previous?.ticker, ticker) : undefined,
  });
}

export function researchPriceQuery(
  ticker: string,
  revision?: string | null,
  interval = "1d",
  window?: NonNullable<operations["research_prices_v1_research__ticker__prices_get"]["parameters"]["query"]>["window"],
  priority?: RequestInit["priority"],
) {
  return queryOptions({
    queryKey: ["workspace-prices", ticker, interval, window ?? "MAX", revision],
    queryFn: ({ signal }) => readApi<ResearchPriceSeries>(
      `/research/${encodeURIComponent(ticker)}/prices?limit=2000&interval=${interval}${window ? `&window=${window}` : ""}`,
      signal,
      priority,
    ),
    staleTime: 300_000,
    placeholderData: (previous, query) => previousForIdentity(previous, query?.queryKey[1], ticker),
    retry: (count, error) => count < 1 && !isReadTimeout(error),
  });
}

export function seasonalityBenchmarkQuery(ticker: string, revision: string | undefined, priority?: RequestInit["priority"]) {
  return { ...researchPriceQuery(ticker, revision, "1d", undefined, priority), retry: false as const };
}
