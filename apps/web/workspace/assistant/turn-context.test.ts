import type { UIMessage } from "ai";
import { describe, expect, it } from "vitest";
import { mergeResearchChartWindow, type PageTurnContext, type ResearchChartWindows, type RoleCard } from "./context";
import {
  extractTurnContext,
  formatTurnContext,
  resolveTurnTarget,
} from "./turn-context";

const NOW = Date.UTC(2026, 10, 20, 12);

describe("per-turn assistant context resolution and formatting", () => {
  it("uses the bound handoff scope and period instead of the page scope", () => {
    const dailyBrief: RoleCard = {
      role: "daily",
      title: "日报",
      object: "全部投资账户",
      context: { benchmark: "VOO" },
      origin: { page: "overview", search: "range=1D", snapshotId: "pub-daily" },
      questions: ["Q1"],
    };
    const resolved = resolveTurnTarget(dailyBrief, "overview", "scope=isa&range=1M", "Europe/London");
    expect(resolved.requestContext).toMatchObject({
      page: "overview",
      role: "daily",
      scope: "broker_total",
      range: "1D",
      snapshotId: "pub-daily",
      object: { benchmark: "VOO" },
    });
    expect(resolved.turnContext).toMatchObject({
      page: "overview",
      role: "daily",
      scope: "broker_total",
      range: "1D",
      snapshotId: "pub-daily",
    });
    expect(formatTurnContext(resolved.turnContext, "zh", "Europe/London", NOW)).toBe(
      "日报 · 全部投资账户 · 1D",
    );
    expect(formatTurnContext(resolved.turnContext, "en", "Europe/London", NOW)).toBe(
      "Daily brief · All investment accounts · 1D",
    );
  });

  it("distinguishes all benchmarks from the full period without changing the selection", () => {
    const selection = { page: "analytics", scope: "invest", range: "ALL", benchmark: "ALL" };
    const { requestContext, turnContext } = resolveTurnTarget(null, "analytics", "", "Europe/London", selection);
    expect(formatTurnContext(turnContext, "zh", "Europe/London", NOW)).toBe("收益与风险 · 投资账户 · 全部 · 全部基准");
    expect(formatTurnContext(turnContext, "en", "Europe/London", NOW)).toBe("Performance · Invest · All · All benchmarks");
    expect(requestContext).toMatchObject(selection);
  });

  it("resolves and formats page scope, range, research lens, ticker, and selected date windows", () => {
    const analytics = resolveTurnTarget(null, "analytics", "scope=invest&range=1D&benchmark=VOO", "Europe/London",
      { page: "analytics", scope: "isa", range: "3M", benchmark: "QQQ" });
    expect(formatTurnContext(analytics.turnContext, "zh", "Europe/London", NOW)).toBe(
      "收益与风险 · ISA · 3M · QQQ",
    );
    expect(formatTurnContext(analytics.turnContext, "en", "Europe/London", NOW)).toBe(
      "Performance · ISA · 3M · QQQ",
    );

    const research = resolveTurnTarget(
      null,
      "research",
      "ticker=STALE&view=technical",
      "Europe/London",
      { page: "research", ticker: "NVDA", lens: "valuation", range: "6M" },
    );
    expect(formatTurnContext(research.turnContext, "zh", "Europe/London", NOW)).toBe("NVDA · 估值 · 6M");
    expect(formatTurnContext(research.turnContext, "en", "Europe/London", NOW)).toBe("NVDA · Valuation · 6M");

    const attribution: RoleCard = {
      role: "attribution",
      title: "归因",
      object: "2026-01-06 – 2026-01-20",
      context: {
        scope: "isa",
        range: "1M",
        view: "returns",
        benchmark: "VOO",
        start: "2026-01-06",
        end: "2026-01-20",
      },
      origin: {
        page: "analytics",
        search: "scope=isa&range=1M&benchmark=VOO",
        snapshotId: "pub-2",
      },
      questions: [],
    };
    const brushed = resolveTurnTarget(attribution, "holdings", "", "Europe/London");
    expect(formatTurnContext(brushed.turnContext, "zh", "Europe/London", NOW)).toBe(
      "归因 · ISA · 1月6日 – 1月20日 · VOO",
    );
    expect(formatTurnContext(brushed.turnContext, "en", "Europe/London", NOW)).toBe(
      "Attribution · ISA · 6 Jan – 20 Jan · VOO",
    );
  });

  it("uses the displayed Analytics window and Research range independently of URL defaults", () => {
    const analytics = resolveTurnTarget(null, "analytics", "range=1D", "Europe/London", {
      page: "analytics", scope: "isa", range: "ALL", start: "2026-01-06", end: "2026-01-20", benchmark: "QQQ",
    });
    expect(analytics.requestContext).toMatchObject({ start: "2026-01-06", end: "2026-01-20", benchmark: "QQQ" });
    expect(formatTurnContext(analytics.turnContext, "en", "Europe/London", NOW))
      .toBe("Performance · ISA · 6 Jan – 20 Jan · QQQ");
    for (const range of ["3M", "5D"]) {
      const turn = resolveTurnTarget(null, "research", "", "Europe/London", { page: "research", ticker: "NVDA", lens: "technical", range });
      expect(turn.requestContext).toMatchObject({ page: "research", lens: "technical", ticker: "NVDA", range });
      expect(formatTurnContext(turn.turnContext, "en", "Europe/London", NOW)).toBe(`NVDA · Price · ${range}`);
    }
  });

  it("extracts valid turnContext from UIMessage metadata and returns null for older turns", () => {
    const legacy: UIMessage = {
      id: "old",
      role: "user",
      parts: [{ type: "text", text: "Older question" }],
    };
    expect(extractTurnContext(legacy)).toBeNull();

    const emptyMeta: UIMessage = {
      id: "empty",
      role: "user",
      metadata: { pydantic_ai: { timestamp: "2026-11-20T12:00:00Z" } },
      parts: [{ type: "text", text: "Older stored turn" }],
    };
    expect(extractTurnContext(emptyMeta)).toBeNull();

    const stored: UIMessage = {
      id: "new",
      role: "user",
      metadata: {
        turnContext: {
          page: "analytics",
          scope: "isa",
          range: "3M",
          snapshotId: "pub-9",
          ignoredField: "drop-me",
        },
      },
      parts: [{ type: "text", text: "What moved?" }],
    };
    expect(extractTurnContext(stored)).toEqual({
      page: "analytics",
      scope: "isa",
      range: "3M",
      snapshotId: "pub-9",
    });
  });

  it("uses the same localized selection label in the composer and History", () => {
    const exposure: RoleCard = {
      role: "exposure",
      title: "敞口",
      object: "美国",
      context: { dimension: "country", category: "United States" },
      origin: { page: "holdings", search: "", snapshotId: "pub-3" },
      questions: [],
    };
    const resolved = resolveTurnTarget(exposure, "holdings", "", "Europe/London");
    const stored = extractTurnContext({
      id: "exposure",
      role: "user",
      parts: [{ type: "text", text: "Question" }],
      metadata: { turnContext: resolved.requestContext },
    });
    for (const context of [resolved.turnContext, stored!]) {
      expect(formatTurnContext(context, "zh", "Europe/London", NOW)).toBe("敞口 · 美国 · 全部投资账户");
      expect(formatTurnContext(context, "en", "Europe/London", NOW)).toBe("Exposure · United States · All investment accounts");
    }
  });

  it("preserves listing, chart series id, and chart window dates on research turns while displaying the range label", () => {
    const resolved = resolveTurnTarget(null, "research", "", "Europe/London", {
      page: "research",
      ticker: "MSFT",
      listing: "US:MSFT",
      publishedSeriesId: "0123456789abcdef0123",
      lens: "technical",
      range: "3M",
      start: "2026-01-01",
      end: "2026-02-03",
      snapshotId: "pub-15",
    });
    expect(resolved.requestContext).toMatchObject({
      page: "research",
      ticker: "MSFT",
      listing: "US:MSFT",
      publishedSeriesId: "0123456789abcdef0123",
      lens: "technical",
      range: "3M",
      start: "2026-01-01",
      end: "2026-02-03",
      snapshotId: "pub-15",
    });
    expect(resolved.turnContext).toMatchObject({
      page: "research",
      ticker: "MSFT",
      listing: "US:MSFT",
      publishedSeriesId: "0123456789abcdef0123",
      range: "3M",
      start: "2026-01-01",
      end: "2026-02-03",
    });
    expect(formatTurnContext(resolved.turnContext, "zh", "Europe/London", NOW)).toBe("MSFT · 价格 · 3M");
    expect(formatTurnContext(resolved.turnContext, "en", "Europe/London", NOW)).toBe("MSFT · Price · 3M");

    const stored = extractTurnContext({
      id: "research-range",
      role: "user",
      parts: [{ type: "text", text: "What moved the price?" }],
      metadata: { turnContext: resolved.requestContext },
    });
    expect(formatTurnContext(stored!, "zh", "Europe/London", NOW)).toBe("MSFT · 价格 · 3M");

    const overviewResolved = resolveTurnTarget(null, "research", "", "Europe/London", {
      page: "research",
      ticker: "SYNT",
      lens: "overview",
      range: "3M",
      start: "2025-11-03",
      end: "2026-01-30",
      snapshotId: "pub-15",
    });
    expect(formatTurnContext(overviewResolved.turnContext, "zh", "Europe/London", NOW)).toBe("SYNT · 概览 · 3M");

    const datelessRange = resolveTurnTarget(null, "research", "", "Europe/London", {
      page: "research",
      ticker: "SYNT",
      lens: "technical",
      start: "2026-01-06",
      end: "2026-01-20",
      snapshotId: "pub-15",
    });
    expect(formatTurnContext(datelessRange.turnContext, "en", "Europe/London", NOW)).toBe("SYNT · Price · 6 Jan – 20 Jan");

    const citedSpan = resolveTurnTarget(null, "research", "", "Europe/London", {
      page: "research",
      ticker: "SYNT",
      lens: "analyst",
      range: "3M",
      snapshotId: "pub-15",
      observation: { kind: "research_earnings", evidenceId: "ev_1", date: "2026-01-06", end: "2026-01-20" },
    });
    expect(formatTurnContext(citedSpan.turnContext, "en", "Europe/London", NOW))
      .toBe("SYNT · Estimates · Earnings · 6 Jan – 20 Jan");
  });

  it("binds typed index questions only to the selected index, lens and snapshot", () => {
    const page = {
      page: "research", indexId: "synthetic-index", ticker: "^SYN", lens: "technical", snapshotId: "snap-A",
    };
    const window = {
      range: "1Y", publishedSeriesId: "a".repeat(20), start: "2025-11-10", end: "2026-11-10",
    };
    const technical = { identity: page.indexId, snapshotId: page.snapshotId, ...window };
    const selection = mergeResearchChartWindow(page, { technical });
    const resolved = resolveTurnTarget(null, "research", "", "Europe/London", selection);
    expect(resolved.requestContext).toEqual({ ...page, ...window, timezone: "Europe/London" });
    expect(formatTurnContext(resolved.turnContext, "zh", "Europe/London", NOW)).toBe("^SYN · 价格 · 1Y");

    for (const change of [
      { indexId: "synthetic-second" },
      { lens: "overview" },
      { lens: "tracking" },
      { snapshotId: "snap-B" },
      { snapshotId: undefined },
    ]) {
      const next = { ...page, ...change };
      expect(mergeResearchChartWindow(next, { technical })).toEqual(next);
    }
    expect(mergeResearchChartWindow(page, { technical: { ...technical, snapshotId: undefined } })).toEqual(page);
  });

  it("pins the displayed chart snapshot atomically without mixing page and chart snapshots across refresh orders", () => {
    const seriesA = "aaaaaaaaaaaaaaaaaaaa";
    const seriesB = "bbbbbbbbbbbbbbbbbbbb";
    const pageA: PageTurnContext = {
      page: "research",
      ticker: "MSFT",
      listing: "US:MSFT",
      lens: "technical",
      snapshotId: "snap-A",
    };
    const pageB: PageTurnContext = {
      ...pageA,
      listing: "XLON:MSFT",
      snapshotId: "snap-B",
    };
    const chartA: ResearchChartWindows = {
      technical: {
        identity: "MSFT",
        range: "3M",
        snapshotId: "snap-A",
        publishedSeriesId: seriesA,
        start: "2025-11-01",
        end: "2026-02-01",
      },
    };
    const chartB: ResearchChartWindows = {
      technical: {
        identity: "MSFT",
        range: "6M",
        snapshotId: "snap-B",
        publishedSeriesId: seriesB,
        start: "2025-08-03",
        end: "2026-02-03",
      },
    };

    const steadyA = mergeResearchChartWindow(pageA, chartA);
    expect(steadyA).toMatchObject({
      snapshotId: "snap-A",
      listing: "US:MSFT",
      range: "3M",
      publishedSeriesId: seriesA,
      start: "2025-11-01",
      end: "2026-02-01",
    });

    const pageUpdatedFirst = mergeResearchChartWindow(pageB, chartA);
    expect(pageUpdatedFirst).toEqual({
      page: "research",
      ticker: "MSFT",
      lens: "technical",
      snapshotId: "snap-A",
      range: "3M",
      publishedSeriesId: seriesA,
      start: "2025-11-01",
      end: "2026-02-01",
    });
    expect(pageUpdatedFirst?.listing).toBeUndefined();
    const resolvedPageFirst = resolveTurnTarget(null, "research", "", "Europe/London", pageUpdatedFirst);
    expect(resolvedPageFirst.requestContext.snapshotId).toBe("snap-A");
    expect(resolvedPageFirst.requestContext.listing).toBeUndefined();
    expect(resolvedPageFirst.requestContext.range).toBe("3M");
    expect(resolvedPageFirst.requestContext.publishedSeriesId).toBe(seriesA);
    expect(resolvedPageFirst.requestContext.start).toBe("2025-11-01");
    expect(resolvedPageFirst.requestContext.end).toBe("2026-02-01");

    const chartUpdatedFirst = mergeResearchChartWindow(pageA, chartB);
    expect(chartUpdatedFirst).toEqual({
      page: "research",
      ticker: "MSFT",
      lens: "technical",
      snapshotId: "snap-B",
      range: "6M",
      publishedSeriesId: seriesB,
      start: "2025-08-03",
      end: "2026-02-03",
    });
    expect(chartUpdatedFirst?.listing).toBeUndefined();
    const resolvedChartFirst = resolveTurnTarget(null, "research", "", "Europe/London", chartUpdatedFirst);
    expect(resolvedChartFirst.requestContext.snapshotId).toBe("snap-B");
    expect(resolvedChartFirst.requestContext.listing).toBeUndefined();
    expect(resolvedChartFirst.requestContext.range).toBe("6M");
    expect(resolvedChartFirst.requestContext.publishedSeriesId).toBe(seriesB);
    expect(resolvedChartFirst.requestContext.start).toBe("2025-08-03");
    expect(resolvedChartFirst.requestContext.end).toBe("2026-02-03");

    const settledB = mergeResearchChartWindow(pageB, chartB);
    expect(settledB).toMatchObject({
      snapshotId: "snap-B",
      listing: "XLON:MSFT",
      range: "6M",
      publishedSeriesId: seriesB,
      start: "2025-08-03",
      end: "2026-02-03",
    });

    const missingPageSnapshot = mergeResearchChartWindow({ ...pageA, snapshotId: undefined }, chartA);
    expect(missingPageSnapshot).toEqual({
      page: "research",
      ticker: "MSFT",
      lens: "technical",
      snapshotId: "snap-A",
      range: "3M",
      publishedSeriesId: seriesA,
      start: "2025-11-01",
      end: "2026-02-01",
    });
    expect(missingPageSnapshot?.listing).toBeUndefined();

    const missingChartSnapshot = mergeResearchChartWindow(pageA, {
      technical: { ...chartA.technical!, snapshotId: undefined },
    });
    expect(missingChartSnapshot).toEqual(pageA);
    expect(missingChartSnapshot?.publishedSeriesId).toBeUndefined();
    expect(missingChartSnapshot?.range).toBeUndefined();

    const citedPage: PageTurnContext = {
      ...pageB,
      observation: { kind: "research_position", evidenceId: "ev_cited" },
    };
    expect(mergeResearchChartWindow(citedPage, chartB)).toEqual(citedPage);
  });
});
