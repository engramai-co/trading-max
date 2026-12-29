import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import { clearDeviceCache, deviceSessionQuery } from "./device-session";
import { snapshotCacheStorageKey } from "@/lib/snapshot-cache";

afterEach(() => vi.unstubAllGlobals());

it("silently registers once, polls within 30 seconds and drops the local copy on denial", async () => {
  const client = new QueryClient();
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 201 }))
    .mockResolvedValueOnce(Response.json({ currentId: "phone", sessions: [] }))
    .mockResolvedValueOnce(new Response(null, {status: 401}));
  vi.stubGlobal("fetch", fetch);
  const query = deviceSessionQuery(true);
  expect(query.refetchInterval).toBeLessThan(30_000);
  expect(query.refetchIntervalInBackground).toBe(true);
  expect(await client.fetchQuery(query)).toMatchObject({currentId: "phone"});
  client.setQueryData(["portfolio"], { data: "private" });
  const local = storage(snapshotCacheStorageKey, "mx-overview-layout-v3:test", "trading_max-locale");
  const tab = storage("tm-research-note-draft:TEST:new", "tm-research-zoom:TEST");
  vi.stubGlobal("localStorage", local);
  vi.stubGlobal("sessionStorage", tab);
  expect(await client.fetchQuery(query)).toBeNull();
  clearDeviceCache(client);
  expect(client.getQueryData(["portfolio"])).toBeUndefined();
  expect(client.getQueryData(query.queryKey)).toBeNull();
  expect(local.getItem(snapshotCacheStorageKey)).toBeNull();
  expect(local.getItem("mx-overview-layout-v3:test")).toBeNull();
  expect(local.getItem("trading_max-locale")).toBe("value");
  expect(tab.length).toBe(0);
  expect(fetch.mock.calls.map(([,init]) => init.method ?? "GET")).toEqual(["POST", "GET", "GET"]);
});

function storage(...keys: string[]) {
  return {
    get length() { return keys.length; },
    key: (index: number) => keys[index] ?? null,
    getItem: (key: string) => keys.includes(key) ? "value" : null,
    removeItem: (key: string) => { keys = keys.filter(value => value !== key); },
  };
}

it("retains the phone cache on transient errors and never retries writes", async () => {
  const client = new QueryClient();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ currentId: "phone", sessions: [] }))
    .mockResolvedValueOnce(new Response(null, {status: 503}));
  vi.stubGlobal("fetch", fetch);
  const query = deviceSessionQuery(false);
  await client.fetchQuery(query);
  await expect(client.fetchQuery(query)).rejects.toThrow();
  expect(client.getQueryData(query.queryKey)).toMatchObject({currentId: "phone"});
  expect(fetch).toHaveBeenCalledTimes(2);
});
