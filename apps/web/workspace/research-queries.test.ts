import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import listingRefusal from "../tests/fixtures/listing-prices-unavailable.json";
import { ApiError } from "./data";
import { researchLensQuery, researchPriceQuery } from "./research-queries";

afterEach(() => vi.unstubAllGlobals());

describe("research requests", () => {
  it("preserves the listing refusal the price chart uses to hide cached bars", async () => {
    const client = new QueryClient();
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(listingRefusal, { status: 404 })));
    const request = client.fetchQuery({ ...researchPriceQuery("TEST.L"), retry: false });
    await expect(request).rejects.toBeInstanceOf(ApiError);
    await expect(request).rejects.toMatchObject({ status: 404, message: "security-price-history-unavailable" });
    client.clear();
  });

  it("coalesces equivalent consumers without mixing tickers or history windows", async () => {
    const client = new QueryClient();
    const fetch = vi.fn(async () => Response.json({ ticker: "TEST", points: [] }));
    vi.stubGlobal("fetch", fetch);
    await Promise.all([
      client.fetchQuery(researchPriceQuery("TEST", "study-1")),
      client.fetchQuery(researchPriceQuery("TEST", "study-1", "1d")),
    ]);
    expect(fetch).toHaveBeenCalledTimes(1);
    await client.fetchQuery(researchPriceQuery("TEST", "study-1", "1d", "3M"));
    await client.fetchQuery(researchPriceQuery("OTHER", "study-1"));
    expect(fetch).toHaveBeenCalledTimes(3);
    client.clear();
  });

  it.each([true, false])("retains lens placeholders only within preview=%s", (preview) => {
    const client = new QueryClient();
    const first = researchLensQuery("TEST", "overview", "study-1", "summary", preview);
    const snapshot = { ticker: "TEST" };
    client.setQueryData<typeof snapshot>(first.queryKey, snapshot);
    const observer = new QueryObserver(client, { ...first, enabled: false });
    const next = researchLensQuery("TEST", "overview", "study-2", "summary", preview);
    observer.setOptions({ ...next, enabled: false });
    expect(observer.getCurrentResult().data).toBe(snapshot);
    const otherTier = researchLensQuery("TEST", "overview", "study-2", "summary", !preview);
    observer.setOptions({ ...otherTier, enabled: false });
    expect(observer.getCurrentResult().data).toBeUndefined();
    client.clear();
  });

  it("keeps prefetched seasonality fresh until its revision changes or is invalidated", async () => {
    const client = new QueryClient();
    const fetch = vi.fn(async () => Response.json({ ticker: "TEST" }));
    vi.stubGlobal("fetch", fetch);
    const options = researchLensQuery("TEST", "technical", "study-1", "seasonality");
    const age = { updatedAt: Date.now() - 61_000 };
    await client.prefetchQuery(options);
    client.setQueryData(options.queryKey, (data) => data, age);
    await client.fetchQuery(options);
    expect(fetch).toHaveBeenCalledTimes(1);

    await client.invalidateQueries({ queryKey: options.queryKey });
    await client.fetchQuery(options);
    await client.fetchQuery(researchLensQuery("TEST", "technical", "study-2", "seasonality"));
    expect(fetch).toHaveBeenCalledTimes(3);

    const unversioned = researchLensQuery("TEST", "technical", undefined, "seasonality");
    await client.prefetchQuery(unversioned);
    client.setQueryData(unversioned.queryKey, (data) => data, age);
    await client.fetchQuery(unversioned);
    expect(fetch).toHaveBeenCalledTimes(5);
    client.clear();
  });

  it("aborts an obsolete request all the way to fetch", async () => {
    const client = new QueryClient();
    let signal: AbortSignal | undefined;
    vi.stubGlobal("fetch", vi.fn((_url, init) => new Promise((_resolve, reject) => {
      signal = init.signal;
      signal?.addEventListener("abort", () => reject(new DOMException("Cancelled", "AbortError")));
    })));
    const request = client.fetchQuery(researchLensQuery("TEST", "overview", "study-1", "summary"));
    const result = request.catch(() => "cancelled");
    await client.cancelQueries({ queryKey: ["workspace-research", "TEST"] });
    expect(signal?.aborted).toBe(true);
    expect(await result).toBe("cancelled");
    client.clear();
  });
});
