import type { ECharts } from "echarts";
import { describe, expect, it } from "vitest";
import {
  compactPriceRanges,
  zoomPriceChart,
  incompletePriceRange,
  leaveFullChartParams,
  priceRanges,
  resolvePriceInterval,
  supportsPriceRange,
} from "./research-price-settings";

describe("security chart range and interval", () => {
  it("zooms repeatedly from the live chart without session storage", () => {
    let range = { start: 0, end: 100 };
    const chart = {
      getOption: () => ({ dataZoom: [range] }),
      dispatchAction: ({ start, end }: typeof range) => { range = { start, end }; },
    } as unknown as ECharts;
    zoomPriceChart(chart, 0.65);
    expect(range.end - range.start).toBe(65);
    zoomPriceChart(chart, 0.65);
    expect(range.end - range.start).toBe(42.25);
    zoomPriceChart(chart, 1.55);
    expect(range.end - range.start).toBeCloseTo(65.4875);
    zoomPriceChart(chart, 0.01);
    expect(range.end - range.start).toBe(5);
  });

  it("clears every setting that only the full chart can change when leaving it", () => {
    expect(leaveFullChartParams()).toEqual({
      benchmark: null,
      priceScale: null,
      maPeriods: null,
      rsi: null,
      macd: null,
    });
  });
  it("offers year to date on the compact chart, in the full chart's order", () => {
    expect(compactPriceRanges).toContain("YTD");
    expect(priceRanges.filter((range) => compactPriceRanges.includes(range))).toEqual(
      compactPriceRanges,
    );
    expect(resolvePriceInterval("YTD", null, false)).toBe("1d");
  });
  it("keeps the basic chart readable despite a saved advanced interval", () => {
    expect(resolvePriceInterval("3M", "15m", false)).toBe("1d");
    expect(resolvePriceInterval("1Y", "15m", true)).toBe("1d");
    expect(resolvePriceInterval("1M", "15m", true)).toBe("15m");
    expect(resolvePriceInterval("5D", null, false)).toBe("15m");
    expect(resolvePriceInterval("ALL", null, false)).toBe("1wk");
    expect(supportsPriceRange("60m", "2Y")).toBe(false);
    expect(supportsPriceRange("1wk", "1D")).toBe(false);
  });
  it("detects a quarter falsely presented as a year without flagging holidays", () => {
    expect(incompletePriceRange(["2026-06-17", "2026-09-11"], "1Y")).toBe(true);
    expect(incompletePriceRange(["2025-09-15", "2026-09-11"], "1Y")).toBe(
      false,
    );
    expect(incompletePriceRange(["2026-01-05", "2026-09-11"], "YTD")).toBe(
      false,
    );
    expect(
      incompletePriceRange(["2026-09-09", "2026-09-10", "2026-09-11"], "5D"),
    ).toBe(true);
  });
});
