import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { chartColours } from "../tests/fixtures/theme-colours";
import { Bars, HistoryChart } from "./charts";

let locale = "en";
vi.mock("@/components/locale-provider", () => ({
  useLocale: () => ({ locale, timeZone: "UTC" }),
}));
vi.mock("./plot", () => ({
  Plot: ({ option }: { option: (colours: typeof chartColours) => ChartOptions }) => {
    const { xAxis, yAxis, series } = option(chartColours);
    const value = 100_000_000;
    return xAxis.type === "value"
      ? [xAxis.axisLabel.formatter(value), series[0].label.formatter({ value })].join(" ")
      : yAxis.axisLabel.formatter(value);
  },
}));

type ChartOptions = {
  xAxis: { type: string; axisLabel: { formatter: (v: number) => string } };
  yAxis: { axisLabel: { formatter: (v: number) => string } };
  series: { label: { formatter: (p: { value: number }) => string } }[];
};

it.each([["zh", "1亿"], ["en", (100_000_000).toLocaleString("en-GB", { notation: "compact" })]])("formats chart ticks and bar labels in %s", (language, expected) => {
  locale = language;
  const values = [100_000_000];
  const bars = createElement(Bars, { label: "Volume", labels: ["A"], values });
  expect(renderToStaticMarkup(bars)).toBe(expected + " " + expected);
  const history = createElement(HistoryChart, {
    dates: ["2026-01-01"], lines: [{ name: "A", values }], label: "Volume",
  });
  expect(renderToStaticMarkup(history)).toContain(expected);
});
