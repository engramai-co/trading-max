import type { ResearchLensSnapshot } from "@/lib/types";
import type { components } from "@/lib/api-schema";
import { queryOptions, skipToken } from "@tanstack/react-query";
import { ApiError, api, jsonRequest } from "@/workspace/data";
import type { Preview, ScenarioInput } from "./research-facts";
import type { ResearchPrice } from "./research-price-basis";

const scenarios = ["bear", "base", "bull"] as const;
export type LockedInput = components["schemas"]["LockedInput"];
export type Maintenance = components["schemas"]["ValuationMaintenance"];

export type PreviewRequest = {
  family?: Preview["basis"]["family"];
  formulaVersion?: Preview["formulaVersion"];
  scenarios: Record<string, ScenarioInput>;
  horizon: number;
  dataVersion: string;
  references: NonNullable<Preview["references"]>;
};

export function previewRequest(preview: Preview, horizon: number = preview.horizon): PreviewRequest {
  return {
    family: preview.basis.family,
    formulaVersion: preview.formulaVersion,
    scenarios: Object.fromEntries(scenarios.map((key) => [key, preview.scenarios[key].inputs])),
    horizon,
    dataVersion: preview.basis.dataVersion,
    references: preview.references ?? [],
  };
}

export function editorIdentity(preview: Preview) {
  return JSON.stringify([preview.basis.ticker, preview.defaultSource ?? null, preview.reverseMetric === "year-five-revenue" ? preview.id : previewRequest(preview)]);
}

function research(data: ResearchLensSnapshot) {
  return [data.ticker, data.context?.quote.id ?? null, data.financialFacts?.version ?? null];
}

export function valuationDefaultsQuery(
  data: ResearchLensSnapshot,
  spot?: Pick<ResearchPrice, "source" | "price" | "asOf"> | null,
  family?: Preview["basis"]["family"],
) {
  const parts = [...research(data), family ?? null];
  return queryOptions({
    queryKey: [
      "valuation-workbench",
      ...parts,
      spot ? [spot.source, spot.price, spot.asOf] : null,
    ],
    queryFn: async ({ client, signal }) => {
      const preview = await api<Preview>(
        `/research/${encodeURIComponent(data.ticker)}/valuation-preview${family ? "?family=" + family : ""}`,
        { signal, headers: { "x-valuation-contract": "2" } },
      );
      client.setQueryData(loadedValuationQuery(data, family).queryKey, preview);
      return preview;
    },
    retry: (failures, error) => failures < 1 && !(error instanceof ApiError),
    placeholderData: (previous, query) =>
      query && parts.every((part, index) => query.queryKey[index + 1] === part)
        ? previous
        : undefined,
  });
}

export function loadedValuationQuery(data: ResearchLensSnapshot, family?: Preview["basis"]["family"]) {
  return queryOptions<Preview>({
    queryKey: ["valuation-workbench", ...research(data), family ?? null, "loaded"],
    queryFn: skipToken,
  });
}

export function workbenchState(
  current: { data?: Preview; isError: boolean },
  loaded: Preview | undefined,
) {
  const preview = current.data ?? loaded;
  if (preview) return { view: "editor" as const, preview, refreshFailed: current.isError };
  return current.isError ? { view: "error" as const } : { view: "pending" as const };
}

export function valuationPreviewQuery(initial: Preview, request: PreviewRequest) {
  const { basis } = initial;
  return queryOptions({
    queryKey: [
      "valuation-preview",
      initial.id,
      [basis.spotSource, basis.spot, basis.spotAsOf],
      JSON.stringify(request),
    ],
    queryFn: ({ signal }) =>
      api<Preview>(`/research/${encodeURIComponent(basis.ticker)}/valuation-preview`, {
        ...jsonRequest("POST", request),
        headers: { "Content-Type": "application/json", "x-valuation-contract": "2" },
        signal,
      }),
    staleTime: Infinity,
    retry: false,
  });
}

export function sortedLocks(locked: LockedInput[]) {
  const order = (lock: LockedInput) => lock.scenario + "." + lock.field;
  return [...new Map(locked.map((lock) => [order(lock), lock])).values()]
    .sort((a, b) => order(a).localeCompare(order(b)));
}

export function valuationMaintenanceQuery(
  initial: Preview,
  modelId: string | undefined,
  request: PreviewRequest,
  locked: LockedInput[],
  publication: string | null | undefined,
  enabled: boolean,
) {
  const { basis } = initial;
  const run = publication ?? null;
  const body = {
    modelId,
    horizon: request.horizon,
    scenarios: request.scenarios,
    dataVersion: request.dataVersion,
    lockedInputs: sortedLocks(locked),
  };
  return queryOptions({
    queryKey: [
      "valuation-maintenance",
      basis.ticker,
      initial.id,
      run,
      [basis.spotSource, basis.spot, basis.spotAsOf],
      JSON.stringify(body),
    ],
    queryFn: ({ signal }) =>
      api<Maintenance>(`/research/${encodeURIComponent(basis.ticker)}/valuation-maintenance`, {
        ...jsonRequest("POST", body),
        signal,
      }),
    enabled: enabled && Boolean(modelId),
    staleTime: Infinity,
    retry: false,
    placeholderData: (previous, query) => (query?.queryKey[3] === run ? previous : undefined),
  });
}
