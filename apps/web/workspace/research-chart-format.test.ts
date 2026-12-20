import { describe, expect, it } from "vitest";
import { researchTimeAxis } from "./research-chart-format";

const at = (day: string) => Date.parse(day + "T00:00:00Z");
const now = at("2026-11-18");

describe("research time axis", () => {
  it("names the month on every label of a short archive, never a bare day", () => {
    const axis = researchTimeAxis(at("2026-11-11"), at("2026-11-18"), "en", now);
    expect(axis.minInterval).toBe(86_400_000);
    expect(axis.formatter(at("2026-11-12"))).toBe("12 Nov");
    expect(researchTimeAxis(at("2026-11-11"), at("2026-11-18"), "zh", now).formatter(at("2026-11-12"))).toBe("11月12日");
    expect(axis.formatter(at("2025-12-30"))).toBe("30 Dec 2025");
  });

  it("labels months across a year and names the year on January and before the first January", () => {
    for (const [locale, first, january, month] of [["en", "Dec 2025", "2026", "Feb"], ["zh", "2025年12月", "2026", "2月"]] as const) {
      const axis = researchTimeAxis(at("2025-11-03"), at("2026-11-17"), locale, now);
      expect(axis.minInterval).toBeGreaterThanOrEqual(28 * 86_400_000);
      expect(axis.formatter(at("2025-12-01"))).toBe(first);
      expect(axis.formatter(at("2026-01-01"))).toBe(january);
      expect(axis.formatter(at("2026-02-01"))).toBe(month);
    }
  });

  it("labels trailing P/E across years and every day in a short NTM history", () => {
    const trailing = researchTimeAxis(at("2024-01-02"), at("2025-07-03"), "en", now);
    expect(["2024-08-01", "2025-01-01", "2025-06-01"].map(day => trailing.formatter(at(day))))
      .toEqual(["Aug 2024", "2025", "Jun"]);
    const ntm = researchTimeAxis(at("2026-08-01"), at("2026-08-05"), "en", now);
    expect([1, 2, 3, 4, 5].map(day => ntm.formatter(Date.UTC(2026, 7, day))))
      .toEqual(["1 Aug", "2 Aug", "3 Aug", "4 Aug", "5 Aug"]);
  });

  it("labels years across a long history", () => {
    const axis = researchTimeAxis(at("2019-01-02"), at("2026-11-17"), "zh", now);
    expect(axis.minInterval).toBeGreaterThanOrEqual(365 * 86_400_000);
    expect(axis.formatter(at("2021-01-01"))).toBe("2021");
  });
});
