import { QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ResearchLensSnapshot } from "@/lib/types";
import { createQueryClient } from "@/ui/query-client";
import type { Preview } from "./research-facts";
import {
  editorIdentity,
  loadedValuationQuery,
  previewRequest,
  valuationDefaultsQuery,
  valuationMaintenanceQuery,
  valuationPreviewQuery,
  workbenchState,
  type PreviewRequest,
} from "./valuation-queries";

afterEach(() => vi.unstubAllGlobals());

const lens = {
  ticker: "SYNT",
  context: { quote: { id: "quote-1" } },
  financialFacts: { version: "facts-1" },
} as unknown as ResearchLensSnapshot;
const inputs = {
  rampYears: 3,
  revenueCagr: 0.1,
  targetFcfMargin: 0.15,
  discountRate: 0.1,
  exitFcfMultiple: 15,
  shareCagr: 0,
};
const spot100 = { source: "broker" as const, price: 100, asOf: "2026-11-04T15:40:00Z" };
const spot120 = { source: "broker" as const, price: 120, asOf: "2026-11-04T15:50:00Z" };

function preview(spot: typeof spot100, scenarios: PreviewRequest["scenarios"] = {}): Preview {
  return {
    id: `preview-${spot.price}`,
    basis: {
      ticker: "SYNT",
      quoteId: "quote-1",
      dataVersion: "research-1",
      currency: "USD",
      spot: spot.price,
      spotSource: spot.source,
      spotAsOf: spot.asOf,
    },
    horizon: 5,
    scenarios: Object.fromEntries(
      ["bear", "base", "bull"].map((key) => [key, { inputs: scenarios[key] ?? inputs }]),
    ),
    references: [],
    defaultSource: "configured-scenarios",
  } as unknown as Preview;
}

function service() {
  const state = { spot: spot100, bodies: [] as PreviewRequest[], defaultsDown: false };
  const fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    const body = init?.body ? (JSON.parse(String(init.body)) as PreviewRequest) : null;
    if (!body && state.defaultsDown)
      return Response.json({ detail: "synthetic outage" }, { status: 503 });
    if (body) state.bodies.push(body);
    return Response.json(preview(state.spot, body?.scenarios));
  });
  vi.stubGlobal("fetch", fetch);
  return { state, fetch };
}

const edited = (revenueCagr: number): PreviewRequest => ({
  ...previewRequest(preview(spot100)),
  scenarios: { bear: inputs, base: { ...inputs, revenueCagr }, bull: inputs },
});

function workbench(client: ReturnType<typeof createQueryClient>, data: ResearchLensSnapshot) {
  const defaults = new QueryObserver(client, valuationDefaultsQuery(data, spot100));
  const loaded = new QueryObserver(client, loadedValuationQuery(data));
  const stop = [defaults.subscribe(() => {}), loaded.subscribe(() => {})];
  return {
    defaults,
    loaded,
    view: () => workbenchState(defaults.getCurrentResult(), loaded.getCurrentResult().data),
    stop: () => stop.forEach((unsubscribe) => unsubscribe()),
  };
}

async function editThenFail() {
  const client = createQueryClient();
  const { state } = service();
  const page = workbench(client, lens);
  await vi.waitFor(() => expect(page.view()).toMatchObject({ view: "editor" }));
  const editing = page.view();
  if (editing.view !== "editor") throw new Error("no editor");
  await client.fetchQuery(valuationPreviewQuery(editing.preview, edited(0.2)));
  state.spot = spot120;
  state.defaultsDown = true;
  page.defaults.setOptions(valuationDefaultsQuery(lens, spot120));
  await vi.waitFor(() => expect(page.defaults.getCurrentResult().isError).toBe(true));
  return { client, state, page, editing };
}

describe("valuation previews", () => {
  it("fetches the defaults again when the broker price moves from 100 to 120", async () => {
    const client = createQueryClient();
    const { state, fetch } = service();
    expect((await client.fetchQuery(valuationDefaultsQuery(lens, spot100))).basis.spot).toBe(100);
    state.spot = spot120;
    expect((await client.fetchQuery(valuationDefaultsQuery(lens, spot120))).basis.spot).toBe(120);
    expect(fetch).toHaveBeenCalledTimes(2);
    await client.fetchQuery(valuationDefaultsQuery(lens, spot120));
    expect(fetch).toHaveBeenCalledTimes(2);
    client.clear();
  });

  it("keeps the editor while a new spot loads, never borrowing another security's preview", async () => {
    const client = createQueryClient();
    const { state } = service();
    const observer = new QueryObserver(client, valuationDefaultsQuery(lens, spot100));
    const unsubscribe = observer.subscribe(() => {});
    await vi.waitFor(() => expect(observer.getCurrentResult().data?.basis.spot).toBe(100));
    state.spot = spot120;
    observer.setOptions(valuationDefaultsQuery(lens, spot120));
    expect(observer.getCurrentResult()).toMatchObject({
      isPending: false,
      isPlaceholderData: true,
      data: { basis: { spot: 100 } },
    });
    await vi.waitFor(() => expect(observer.getCurrentResult().data?.basis.spot).toBe(120));
    const moved = observer.getCurrentResult().data!;
    expect(editorIdentity(moved)).toBe(editorIdentity(preview(spot100)));
    const revised = { ...moved, basis: { ...moved.basis, dataVersion: "research-2" } };
    expect(editorIdentity(revised)).not.toBe(editorIdentity(moved));
    observer.setOptions(valuationDefaultsQuery({ ...lens, ticker: "OTHER" }, spot120));
    expect(observer.getCurrentResult()).toMatchObject({ isPlaceholderData: false, data: undefined });
    unsubscribe();
    client.clear();
  });

  it("recomputes revisited assumptions at the new spot with the research's data version", async () => {
    const client = createQueryClient();
    const { state } = service();
    const at100 = preview(spot100);
    expect((await client.fetchQuery(valuationPreviewQuery(at100, edited(0.2)))).basis.spot).toBe(100);
    await client.fetchQuery(valuationPreviewQuery(at100, edited(0.3)));
    state.spot = spot120;
    const at120 = preview(spot120);
    expect((await client.fetchQuery(valuationPreviewQuery(at120, edited(0.2)))).basis.spot).toBe(120);
    expect((await client.fetchQuery(valuationPreviewQuery(at120, edited(0.3)))).basis.spot).toBe(120);
    expect(state.bodies).toHaveLength(4);
    await client.fetchQuery(valuationPreviewQuery(at120, edited(0.2)));
    expect(state.bodies).toHaveLength(4);
    const sameId = { ...at100, basis: at120.basis };
    expect((await client.fetchQuery(valuationPreviewQuery(sameId, edited(0.3)))).basis.spot).toBe(120);
    expect(state.bodies).toHaveLength(5);
    expect(new Set(state.bodies.map((body) => body.dataVersion))).toEqual(new Set(["research-1"]));
    client.clear();
  });

  it("keeps the editor, its edits and the last preview through a failed refresh", async () => {
    const { client, page, editing } = await editThenFail();
    const failed = page.view();
    expect(failed).toMatchObject({ view: "editor", refreshFailed: true, preview: { basis: { spot: 100 } } });
    if (failed.view !== "editor" || editing.view !== "editor") throw new Error("no editor");
    expect(editorIdentity(failed.preview)).toBe(editorIdentity(editing.preview));
    const kept = client.getQueryData(valuationPreviewQuery(failed.preview, edited(0.2)).queryKey);
    expect(kept?.basis.spot).toBe(100);
    page.stop();
    client.clear();
  });

  it("recomputes the edits at the new spot when a retry succeeds, without resetting them", async () => {
    const { client, state, page, editing } = await editThenFail();
    state.defaultsDown = false;
    await page.defaults.refetch();
    const recovered = page.view();
    expect(recovered).toMatchObject({ view: "editor", refreshFailed: false, preview: { basis: { spot: 120 } } });
    if (recovered.view !== "editor" || editing.view !== "editor") throw new Error("no editor");
    expect(editorIdentity(recovered.preview)).toBe(editorIdentity(editing.preview));
    const revalued = await client.fetchQuery(valuationPreviewQuery(recovered.preview, edited(0.2)));
    expect(revalued.basis.spot).toBe(120);
    page.stop();
    client.clear();
  });

  it("never shows one security's preview for another", async () => {
    const { client, page } = await editThenFail();
    const other = {
      ...lens,
      ticker: "OTHER",
      context: { quote: { id: "quote-9" } },
    } as unknown as ResearchLensSnapshot;
    page.defaults.setOptions(valuationDefaultsQuery(other, spot120));
    page.loaded.setOptions(loadedValuationQuery(other));
    expect(page.view()).toEqual({ view: "pending" });
    await vi.waitFor(() => expect(page.view()).toEqual({ view: "error" }));
    page.defaults.setOptions(valuationDefaultsQuery(lens, spot120));
    page.loaded.setOptions(loadedValuationQuery(lens));
    expect(page.view()).toMatchObject({ view: "editor", preview: { basis: { ticker: "SYNT", spot: 100 } } });
    page.stop();
    client.clear();
  });
});

it("isolates family defaults and replays the chosen formula and family", () => {
  const cash = preview(spot100);
  const bank = {
    ...cash,
    formulaVersion: "statement-equity-v2" as const,
    basis: { ...cash.basis, family: "residual-income" as const },
  };
  expect(valuationDefaultsQuery(lens, spot100, "cash-flow").queryKey).not.toEqual(
    valuationDefaultsQuery(lens, spot100, "residual-income").queryKey,
  );
  expect(loadedValuationQuery(lens, "cash-flow").queryKey).not.toEqual(
    loadedValuationQuery(lens, "residual-income").queryKey,
  );
  expect(previewRequest(bank, 10)).toMatchObject({
    family: "residual-income", formulaVersion: "statement-equity-v2", horizon: 10,
  });
  expect(editorIdentity(bank)).not.toEqual(editorIdentity(cash));
});

it("compares a saved version again after a new publication, never showing the earlier comparison meanwhile", async () => {
  const service = { run: "run-1", requests: 0 };
  vi.stubGlobal("fetch", vi.fn(async () => {
    service.requests += 1;
    return Response.json({ modelId: "saved-version", evidenceKeys: ["consensusEps:" + service.run] });
  }));
  const client = createQueryClient();
  const opened = preview(spot100);
  const compare = (request: PreviewRequest, publication: string) =>
    valuationMaintenanceQuery(opened, "saved-version", request, [], publication, true);
  const review = new QueryObserver(client, compare(previewRequest(opened), "run-1"));
  const stop = review.subscribe(() => {});
  await vi.waitFor(() => expect(review.getCurrentResult().data?.evidenceKeys).toEqual(["consensusEps:run-1"]));
  review.setOptions(compare(edited(0.2), "run-1"));
  expect(review.getCurrentResult()).toMatchObject({ isPlaceholderData: true, data: { evidenceKeys: ["consensusEps:run-1"] } });
  await vi.waitFor(() => expect(review.getCurrentResult().isPlaceholderData).toBe(false));
  service.run = "run-2";
  review.setOptions(compare(edited(0.2), "run-2"));
  expect(review.getCurrentResult()).toMatchObject({ data: undefined, isPlaceholderData: false, isFetching: true });
  await vi.waitFor(() => expect(review.getCurrentResult().data?.evidenceKeys).toEqual(["consensusEps:run-2"]));
  expect(service.requests).toBe(3);
  stop();
  client.clear();
});
