import { describe, expect, it } from "vitest";
import type { TechnicalScoreSummary } from "@/lib/types";
import { factorMeaning, impactTone, stateName, technicalScoreDay } from "./technical-diagnosis";

const en = (_zh: string, english: string) => english;

describe("technical diagnosis presentation", () => {
  it("distinguishes absent inputs from zero contributions", () => {
    expect(impactTone(null)).toBe("");
    expect(impactTone(0)).toBe("");
    expect(factorMeaning({ key: "rsi", value: null, reference: null, contribution: null }, en)).toBe("RSI · Reading unavailable");
  });
  it("respects equality and the existing ADX / RSI rules", () => {
    expect(factorMeaning({ key: "sma50", value: 100, reference: 100, contribution: -10 }, en)).toBe("Close at or below SMA50");
    expect(factorMeaning({ key: "adx", value: 20, reference: 25, contribution: 0 }, en)).toContain("no directional points");
    expect(factorMeaning({ key: "rsi", value: 81, reference: null, contribution: -2 }, en)).toBe("RSI above 80");
  });
  it("does not turn an unscored row into a neutral or bullish diagnosis", () => {
    expect(stateName({ score: null, state: "强势趋势" } as TechnicalScoreSummary, en)).toBe("Not scored");
  });
  it("expects the prior weekday if the listing has no calendar", () => {
    expect(technicalScoreDay(undefined, new Date("2026-11-04T23:00Z")).session).toBe("2026-11-03");
    expect(technicalScoreDay(undefined, new Date("2026-11-09T00:00Z")).session).toBe("2026-11-06");
  });

  it("uses the New York holiday and early close while a tab stays open", () => {
    const quote = {
      timezone: "America/New_York",
      schedule: {
        sessions: [
          { date: "2026-11-25", open: "2026-11-25T14:30Z", close: "2026-11-25T21:00Z" },
          { date: "2026-11-27", open: "2026-11-27T14:30Z", close: "2026-11-27T18:00Z" },
        ],
        until: "2026-11-30T14:30Z",
      },
    };
    expect(technicalScoreDay(quote, new Date("2026-11-27T17:59Z")).session).toBe("2026-11-25");
    expect(technicalScoreDay(quote, new Date("2026-11-27T18:00Z")).session).toBe("2026-11-27");
  });

  it("never rolls back a confirmed close when the schedule has no end", () => {
    const quote = {
      timezone: "America/New_York",
      schedule: {
        sessions: [{ date: "2026-11-30", open: "2026-11-30T14:30Z", close: "2026-11-30T21:00Z" }],
        until: null,
      },
    };
    expect(technicalScoreDay(quote, new Date("2026-11-30T20:59Z")).session).toBe("2026-11-27");
    expect(technicalScoreDay(quote, new Date("2026-11-30T21:00Z")).session).toBe("2026-11-30");
    expect(technicalScoreDay(quote, new Date("2026-11-30T23:00Z")).session).toBe("2026-11-30");
    expect(technicalScoreDay(quote, new Date("2026-12-03T12:00Z")).session).toBe("2026-12-02");
  });

  it("uses the listing's date at London and Tokyo midnight", () => {
    expect(technicalScoreDay({ timezone: "Europe/London" }, new Date("2026-08-31T23:00Z")))
      .toEqual({ today: "2026-09-01", session: "2026-08-31" });
    expect(technicalScoreDay({ timezone: "Asia/Tokyo" }, new Date("2026-11-05T15:00Z")))
      .toEqual({ today: "2026-11-06", session: "2026-11-05" });
  });
});
