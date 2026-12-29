import { runInNewContext } from "node:vm";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  clearOverviewBriefLayout, clearOverviewLayout,
  OVERVIEW_LAYOUT_ACTIVE_KEY, OVERVIEW_LAYOUT_GENERATION_SUFFIX, OVERVIEW_LAYOUT_VERSION_PREFIX,
  overviewLayoutInitScript, parseOverviewLayout,
} from "./overview-layout-storage";

const layout = {
  rows: { stocks: 18, funds: 2 },
  ledger: 1048.59375,
  reading: { range: "1D", summary: 316.5, history: 406, plotTop: 96 },
};

const prefix = OVERVIEW_LAYOUT_VERSION_PREFIX + "a".repeat(64) + ":";
const key = prefix + "total:en:desktop";

function testStorage(entries: Record<string, string>) {
  return Object.assign(Object.create({
    getItem: vi.fn((key: string) => entries[key] ?? null),
    removeItem: vi.fn(function(this: Record<string, string>, key: string) { delete entries[key]; delete this[key]; }),
    setItem: vi.fn(function(this: Record<string, string>, key: string, value: string) { entries[key] = value; this[key] = value; }),
  }), entries) as Storage;
}

function runBootstrap(raw?: string, legacy: Record<string, string> = {}, extra: Record<string, string> = {}) {
  const attributes = new Map<string, string>();
  const properties = new Map<string, string>();
  const parse = vi.fn(JSON.parse);
  const session = testStorage(legacy);
  const persisted = testStorage({ "trading_max-locale": "en", [OVERVIEW_LAYOUT_ACTIVE_KEY]: prefix, ...extra,
    ...(raw === undefined ? {} : { [key]: raw }) });
  runInNewContext(overviewLayoutInitScript("a".repeat(64)), {
    JSON: { parse, stringify: JSON.stringify },
    location: { pathname: "/", search: "" },
    navigator: { onLine: true },
    URLSearchParams,
    matchMedia: () => ({ matches: false }),
    sessionStorage: session,
    localStorage: persisted,
    document: { documentElement: {
      setAttribute: (key: string, value: string) => attributes.set(key, value),
      style: { setProperty: (key: string, value: string) => properties.set(key, value) },
    } },
  });
  return { attributes, properties, parse, removeItem: persisted.removeItem, setItem: persisted.setItem, session, persisted };
}

describe("Overview layout bootstrap", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("clears both layout copies and rotates the generation without randomUUID", () => {
    const generation = key + OVERVIEW_LAYOUT_GENERATION_SUFFIX;
    const local = testStorage({ [key]: "old", [generation]: "previous" });
    const session = testStorage({ [key]: "legacy" });
    vi.stubGlobal("localStorage", local);
    vi.stubGlobal("sessionStorage", session);
    vi.stubGlobal("crypto", { getRandomValues: (values: Uint32Array) => values.fill(1) });
    clearOverviewLayout(key);
    expect(local.getItem(key)).toBeNull();
    expect(session.getItem(key)).toBeNull();
    expect(local.getItem(generation)).toBeTruthy();
    expect(local.getItem(generation)).not.toBe("previous");
  });

  it("uses valid counts and subpixel geometry", () => {
    const raw = JSON.stringify(layout);
    expect(parseOverviewLayout(raw)).toEqual(layout);
    const { attributes, properties, removeItem } = runBootstrap(raw);
    expect(attributes.get("data-mx-boot-ledger")).toBe("rows");
    expect(attributes.get("data-mx-boot-history")).toBe("plot");
    expect(properties.get("--mx-boot-ledger-rows")).toBe("20");
    expect(properties.get("--mx-boot-ledger-height")).toBe("1048.59375px");
    expect(removeItem).not.toHaveBeenCalled();
  });

  it.each([
    { estimated: false, attribution: false },
    { estimated: true, attribution: false },
    { estimated: false, attribution: true },
    { estimated: true, attribution: true },
  ])("applies only the saved disclosure placeholders at first paint (%j)", disclosure => {
    const raw = JSON.stringify({ ...layout, reading: { ...layout.reading, disclosure } });
    expect(parseOverviewLayout(raw)?.reading?.disclosure).toEqual(disclosure);
    const { properties } = runBootstrap(raw);
    expect(properties.get("--mx-boot-estimate-placeholder")).toBe(disclosure.estimated ? "block" : undefined);
    expect(properties.get("--mx-boot-attribution-placeholder")).toBe(disclosure.attribution ? "block" : undefined);
  });

  it("keeps geometry while discarding malformed disclosure flags", () => {
    const raw = JSON.stringify({
      ...layout, reading: { ...layout.reading, disclosure: { estimated: "true", attribution: 1 } },
    });
    expect(parseOverviewLayout(raw)).toEqual(layout);
    const { properties, persisted } = runBootstrap(raw);
    expect(properties.has("--mx-boot-estimate-placeholder")).toBe(false);
    expect(properties.has("--mx-boot-attribution-placeholder")).toBe(false);
    expect(persisted.getItem(key)).toBe(JSON.stringify(layout));
  });

  it("keeps 1.84 counts from either storage area and recalculates all dimensions", () => {
    const old = key.replace(/v\d+:/, "v2:");
    const rows = { stocks: 238, funds: 2, dateTagged: 24 };
    const raw = JSON.stringify({ ...layout, rows, ledger: 21_113.5, sectors: 391, brief: 72 });
    for (const [tab, local] of [[{}, { [old]: raw }], [{ [old]: raw }, {}]]) {
      const { attributes, properties, persisted, session } = runBootstrap(undefined, tab, local);
      expect(attributes.has("data-mx-boot-history")).toBe(false);
      expect(attributes.has("data-mx-boot-ledger-measured")).toBe(false);
      expect(properties.get("--mx-boot-ledger-rows")).toBe("240");
      expect(properties.get("--mx-boot-ledger-groups")).toBe("2");
      expect(persisted.getItem(key)).toBe(JSON.stringify({ rows }));
      expect(persisted.getItem(old)).toBeNull();
      expect(session.getItem(old)).toBeNull();
    }
  });

  it("keeps 1.84 counts in their own account and workspace without replacing current entries", () => {
    const raw = JSON.stringify(layout);
    const previous = prefix.replace(/v\d+:/, "v2:");
    const generation = OVERVIEW_LAYOUT_GENERATION_SUFFIX;
    const {
      persisted,
    } = runBootstrap(raw, { [previous + "isa:en:desktop"]: raw }, {
      [previous + "total:en:desktop"]: JSON.stringify({ rows: { stocks: 240, funds: 0 } }),
      [previous + "invest:en:desktop"]: raw,
      [previous + "invest:en:desktop" + generation]: "repopulated-generation",
      [previous + "isa:en:desktop" + generation]: "previous-generation",
      [previous.replace("a".repeat(64), "b".repeat(64)) + "total:en:desktop"]: raw,
      [previous + "total:en:phone"]: JSON.stringify({ rows: { stocks: 499, funds: 2 } }),
    });
    expect(persisted.getItem(key)).toBe(raw);
    expect(persisted.getItem(prefix + "invest:en:desktop")).toBe(JSON.stringify({ rows: layout.rows }));
    expect(persisted.getItem(prefix + "invest:en:desktop" + generation)).toBe("repopulated-generation");
    expect(persisted.getItem(prefix + "isa:en:desktop")).toBeNull();
    expect(persisted.getItem(prefix + "isa:en:desktop" + generation)).toBe("previous-generation");
    expect(persisted.getItem(prefix + "total:en:phone")).toBeNull();
    expect(Object.keys(persisted).filter(name => name.startsWith("mx-overview-layout-"))).toHaveLength(4);
  });

  it("applies validated sector and brief geometry independently", () => {
    const raw = JSON.stringify({ ...layout, reading: null, sectors: 392.5, brief: 82, briefVisible: true, content: "Synthetic brief text" });
    expect(parseOverviewLayout(raw)).toEqual({ rows: layout.rows, ledger: layout.ledger, sectors: 392.5, brief: 82, briefVisible: true });
    const { properties } = runBootstrap(raw);
    expect(properties.get("--mx-boot-sectors-size")).toBe("392.5px");
    expect(properties.get("--mx-boot-brief-size")).toBe("82px");
    expect(properties.get("--mx-boot-brief-display")).toBe("block");
    expect(parseOverviewLayout(JSON.stringify({ ...layout, sectors: 2_001, brief: -1, briefVisible: true }))).toEqual(layout);
  });

  it("withholds brief bootstrap display when a legacy layout lacks briefVisible", () => {
    const raw = JSON.stringify({ ...layout, brief: 82 });
    expect(parseOverviewLayout(raw)).toEqual({ ...layout, brief: 82 });
    const { properties } = runBootstrap(raw);
    expect(properties.has("--mx-boot-brief-size")).toBe(false);
    expect(properties.has("--mx-boot-brief-display")).toBe(false);
  });

  it("clears brief height and briefVisible across all accounts, locales and viewports for a hidden workspace", () => {
    const scope = "a".repeat(64);
    const foreignScope = "b".repeat(64);
    const otherLocaleKey = prefix + "isa:zh:phone";
    const foreignKey = OVERVIEW_LAYOUT_VERSION_PREFIX + foreignScope + ":total:en:desktop";
    const saved = { ...layout, sectors: 392.5, brief: 82, briefVisible: true };
    const persisted = testStorage({
      "trading_max-locale": "en",
      [OVERVIEW_LAYOUT_ACTIVE_KEY]: prefix,
      [key]: JSON.stringify(saved),
      [otherLocaleKey]: JSON.stringify(saved),
      [key + OVERVIEW_LAYOUT_GENERATION_SUFFIX]: "gen-1",
      [foreignKey]: JSON.stringify(saved),
    });
    const session = testStorage({
      [key]: JSON.stringify(saved),
    });
    vi.stubGlobal("localStorage", persisted);
    vi.stubGlobal("sessionStorage", session);

    clearOverviewBriefLayout(scope);

    expect(parseOverviewLayout(persisted.getItem(key))).toEqual({ ...layout, sectors: 392.5 });
    expect(parseOverviewLayout(persisted.getItem(otherLocaleKey))).toEqual({ ...layout, sectors: 392.5 });
    expect(parseOverviewLayout(session.getItem(key))).toEqual({ ...layout, sectors: 392.5 });
    expect(persisted.getItem(key + OVERVIEW_LAYOUT_GENERATION_SUFFIX)).toBe("gen-1");
    expect(parseOverviewLayout(persisted.getItem(foreignKey))).toEqual(saved);

    const { properties } = runBootstrap(persisted.getItem(key) ?? undefined);
    expect(properties.get("--mx-boot-sectors-size")).toBe("392.5px");
    expect(properties.get("--mx-boot-ledger-height")).toBe("1048.59375px");
    expect(properties.has("--mx-boot-brief-size")).toBe(false);
    expect(properties.has("--mx-boot-brief-display")).toBe(false);
  });

  it("clears brief layout via the active workspace key when scope is omitted", () => {
    const saved = { ...layout, brief: 82, briefVisible: true };
    const persisted = testStorage({
      [OVERVIEW_LAYOUT_ACTIVE_KEY]: prefix,
      [key]: JSON.stringify(saved),
    });
    vi.stubGlobal("localStorage", persisted);

    clearOverviewBriefLayout();

    expect(parseOverviewLayout(persisted.getItem(key))).toEqual(layout);
  });

  it("migrates valid tab-local geometry and removes unsupported or other-workspace keys", () => {
    const raw = JSON.stringify(layout);
    const existing = prefix + "isa:zh:phone";
    const invalid = prefix + "fake:en:desktop";
    const otherScope = OVERVIEW_LAYOUT_VERSION_PREFIX + "b".repeat(64) + ":";
    const foreign = otherScope + "total:en:desktop";
    const { properties, session, persisted } = runBootstrap(
      undefined, { [key]: raw, [foreign]: raw, [existing]: raw },
      { [existing]: JSON.stringify({ rows: { stocks: 4, funds: 0 } }), [invalid]: raw, [foreign]: raw,
        [OVERVIEW_LAYOUT_ACTIVE_KEY]: otherScope },
    );
    expect(properties.get("--mx-boot-ledger-rows")).toBe("20");
    expect(persisted.getItem(key)).toBe(raw);
    expect(persisted.getItem(existing)).toBe(JSON.stringify({ rows: { stocks: 4, funds: 0 } }));
    expect(persisted.getItem(invalid)).toBeNull();
    expect(persisted.getItem(foreign)).toBeNull();
    expect(persisted.getItem(OVERVIEW_LAYOUT_ACTIVE_KEY)).toBe(prefix);
    expect(persisted.getItem("trading_max-locale")).toBe("en");
    expect(Object.keys(session)).toEqual([]);
  });

  it.each([
    ["invalid JSON", "{"],
    ["oversized record", "x".repeat(513)],
    ["invalid row count", '{"rows":{"stocks":-1,"funds":0}}'],
  ])(
    "migrates valid tab-local geometry when the destination contains %s", (_, invalid) => {
      const raw = JSON.stringify(layout);
      const { properties, session, persisted } = runBootstrap(invalid, { [key]: raw });
      expect(properties.get("--mx-boot-ledger-height")).toBe(layout.ledger + "px");
      expect(persisted.getItem(key)).toBe(raw);
      expect(session.getItem(key)).toBeNull();
    },
  );

  it("skips legacy geometry invalidated by a newer generation and prunes other workspace generations", () => {
    const generation = key + OVERVIEW_LAYOUT_GENERATION_SUFFIX;
    const foreign = OVERVIEW_LAYOUT_VERSION_PREFIX + "b".repeat(64) + ":total:en:desktop" + OVERVIEW_LAYOUT_GENERATION_SUFFIX;
    const { properties, session, persisted } = runBootstrap(undefined, { [key]: JSON.stringify(layout) },
      { [generation]: "current-generation", [foreign]: "foreign-generation" });
    expect(properties.has("--mx-boot-ledger-height")).toBe(false);
    expect(persisted.getItem(key)).toBeNull();
    expect(persisted.getItem(generation)).toBe("current-generation");
    expect(persisted.getItem(foreign)).toBeNull();
    expect(session.getItem(key)).toBeNull();
  });

  it("discards an oversized string before parsing its otherwise valid geometry", () => {
    const raw = JSON.stringify({
      ...layout, padding: "x".repeat(128 * 1024),
    });
    expect(parseOverviewLayout(raw)).toBeUndefined();
    const { attributes, properties, parse, removeItem } = runBootstrap(raw);
    expect(parse).not.toHaveBeenCalled();
    expect(attributes.size).toBe(0);
    expect(properties.size).toBe(0);
    expect(removeItem).toHaveBeenCalledOnce();
  });

  it.each([21_113.5, 35_138.5])("keeps the measured height of a 240-row ledger at %s px", ledger => {
    const tall = { ...layout, rows: { stocks: 238, funds: 2 }, ledger };
    const raw = JSON.stringify(tall);
    expect(parseOverviewLayout(raw)).toEqual(tall);
    expect(runBootstrap(raw).properties.get("--mx-boot-ledger-height")).toBe(ledger + "px");
  });

  it.each([
    ["per-row allowance exceeded", { ...layout, ledger: 10_001 }],
    ["absolute ceiling exceeded", { ...layout, rows: { stocks: 498, funds: 2 }, ledger: 200_001 }],
    ["huge ledger", { ...layout, ledger: 500_000 }],
  ])("keeps rows and chart geometry for %s", (_, entry) => {
    const raw = JSON.stringify(entry);
    const fallback = { rows: entry.rows, reading: entry.reading };
    expect(parseOverviewLayout(raw)).toEqual(fallback);
    const { attributes, properties, removeItem, setItem } = runBootstrap(raw);
    expect(attributes.get("data-mx-boot-ledger")).toBe("rows");
    expect(properties.get("--mx-boot-ledger-rows")).toBe(String(entry.rows.stocks + entry.rows.funds));
    expect(properties.has("--mx-boot-ledger-height")).toBe(false);
    expect(attributes.has("data-mx-boot-ledger-measured")).toBe(false);
    expect(attributes.get("data-mx-boot-history")).toBe("plot");
    expect(removeItem).not.toHaveBeenCalled();
    expect(setItem).toHaveBeenCalledWith(expect.any(String), JSON.stringify(fallback));
  });

  it.each([
    { ...layout.reading, summary: 500_000 },
    { ...layout.reading, history: 500_000 },
    { ...layout.reading, plotTop: 500_000 },
    { ...layout.reading, range: "5D" },
    null,
  ])("keeps valid ledger geometry when the chart entry is invalid (%j)", reading => {
    const { rows, ledger } = layout;
    const raw = JSON.stringify({ rows, ledger, reading });
    expect(parseOverviewLayout(raw)).toEqual({ rows, ledger });
    const { attributes, properties, setItem } = runBootstrap(raw);
    expect(attributes.has("data-mx-boot-history")).toBe(false);
    expect(properties.get("--mx-boot-ledger-height")).toBe(ledger + "px");
    expect(setItem).toHaveBeenCalledWith(expect.any(String), JSON.stringify({ rows, ledger }));
  });

  it("keeps a counts-only entry across later reads", () => {
    const fallback = { rows: layout.rows };
    const raw = JSON.stringify(fallback);
    expect(parseOverviewLayout(raw)).toEqual(fallback);
    const { properties, removeItem, setItem } = runBootstrap(raw);
    expect(properties.get("--mx-boot-ledger-rows")).toBe("20");
    expect(properties.has("--mx-boot-ledger-height")).toBe(false);
    expect(removeItem).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
  });

  it("keeps date-badged counts when the measured height fails", () => {
    const rows = { stocks: 238, funds: 2, dateTagged: 24 };
    const raw = JSON.stringify({ ...layout, rows, ledger: 500_000 });
    expect(raw.length).toBeLessThan(512);
    expect(parseOverviewLayout(raw)).toEqual({ rows, reading: layout.reading });
  });

  it("keeps a chartless ledger at first paint even when the measured height fails", () => {
    const rows = { stocks: 240, funds: 0, dateTagged: 24, chart: false };
    const raw = JSON.stringify({ rows, ledger: 500_000 });
    expect(parseOverviewLayout(raw)).toEqual({ rows });
    expect(runBootstrap(raw).attributes.get("data-mx-boot-ledger")).toBe("list");
    const malformed = JSON.stringify({ rows: { ...layout.rows, chart: "false" } });
    expect(runBootstrap(malformed).attributes.get("data-mx-boot-ledger")).toBe("rows");
  });

  it.each([-1, 2.5, 21])("ignores an invalid date-badged count of %s", dateTagged => {
    const raw = JSON.stringify({ ...layout, rows: { ...layout.rows, dateTagged } });
    expect(parseOverviewLayout(raw)).toEqual(layout);
  });

  it.each([
    ["too many rows", { ...layout, rows: { stocks: 500, funds: 1 } }],
    ["negative rows", { ...layout, rows: { stocks: -1, funds: 2 } }],
    ["NaN rows", { ...layout, rows: { stocks: NaN, funds: 2 } }],
    ["fractional rows", { ...layout, rows: { stocks: 1.5, funds: 2 } }],
  ])("discards the whole entry for %s", (_, entry) => {
    const raw = JSON.stringify(entry);
    expect(parseOverviewLayout(raw)).toBeUndefined();
    const { attributes, properties, removeItem } = runBootstrap(raw);
    expect(attributes.size).toBe(0);
    expect(properties.size).toBe(0);
    expect(removeItem).toHaveBeenCalledOnce();
  });
});
