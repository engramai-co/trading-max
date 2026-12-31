import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import { clearDeviceCache, deviceSessionQuery } from "./device-session";
import { snapshotCacheStorageKey } from "@/lib/snapshot-cache";
import { api, sessionCheckEvent } from "@/workspace/data";
import { emptyNoteDraft, loadNoteDraft, saveNoteDraft } from "@/workspace/research-note-draft";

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
  const local = storage(snapshotCacheStorageKey, "mx-overview-layout-v3:test", "trading_max-locale", "tm-research-preference");
  const tab = storage("tm-research-note-draft:TEST:new", "tm-research-zoom:TEST");
  vi.stubGlobal("localStorage", local);
  vi.stubGlobal("sessionStorage", tab);
  expect(await client.fetchQuery(query)).toBeNull();
  clearDeviceCache(client);
  expect(client.getQueryData(["portfolio"])).toBeUndefined();
  expect(client.getQueryData(query.queryKey)).toBeNull();
  expect(await client.fetchQuery(query)).toBeNull();
  expect(local.getItem(snapshotCacheStorageKey)).toBeNull();
  expect(local.getItem("mx-overview-layout-v3:test")).toBeNull();
  expect(local.getItem("trading_max-locale")).toBe("value");
  expect(local.getItem("tm-research-preference")).toBe("value");
  expect(tab.length).toBe(0);
  expect(fetch.mock.calls.map(([,init]) => init.method ?? "GET")).toEqual(["POST", "GET", "GET"]);
});

it("discards research drafts held in memory when Web Storage is unavailable", () => {
  vi.stubGlobal("sessionStorage", undefined);
  const baseline = emptyNoteDraft();
  saveNoteDraft("TEST", undefined, { ...baseline, title: "Private" }, baseline);
  expect(loadNoteDraft("TEST")?.title).toBe("Private");
  clearDeviceCache(new QueryClient());
  expect(loadNoteDraft("TEST")).toBeNull();
});

it("requests a session check on a denied workspace request without replaying it", async () => {
  const window = new EventTarget();
  const check = vi.fn();
  window.addEventListener(sessionCheckEvent, check);
  vi.stubGlobal("window", window);
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 503 }))
    .mockResolvedValueOnce(new Response(null, { status: 401 }));
  vi.stubGlobal("fetch", fetch);
  await expect(api("/profile")).rejects.toMatchObject({ status: 503 });
  expect(check).not.toHaveBeenCalled();
  await expect(api("/profile", { method: "PATCH" })).rejects.toMatchObject({ status: 401 });
  expect(check).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledTimes(2);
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
