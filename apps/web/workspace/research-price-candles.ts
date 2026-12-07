import type { SeriesOption } from "echarts";
import type { ChartColours } from "@/ui/charts/palette";
import type { ResearchPriceSeries } from "@/lib/types";
import type { Reading, ReadingItem } from "./chart-readout";
import { quoteAmount, quoteValue } from "./financial-values";
import { readingTone, signedNumber, signedPercent } from "./reading-format";

export type PriceBar = ResearchPriceSeries["points"][number];

export function candleValues(points: readonly PriceBar[]) {
  return points.map(({ open, close, low, high }) =>
    open != null && high != null && low != null
      && [open, close, low, high].every(Number.isFinite)
      && low <= Math.min(open, close) && high >= Math.max(open, close)
      ? [open, close, low, high] : [null, null, null, null]);
}

export function candleSeries(name: string, data: ReturnType<typeof candleValues>, c: ChartColours): SeriesOption {
  return {
    type: "candlestick",
    name,
    data,
    itemStyle: { color: c.positive, color0: c.negative, borderColor: c.positive, borderColor0: c.negative },
  };
}

export function previousCloses(points: readonly PriceBar[], intraday: boolean, session: (date: string) => string) {
  let day = "", last: number | null = null, reference: number | null = null;
  return points.map((point, index) => {
    if (!intraday) return index > 0 ? points[index - 1].close ?? null : null;
    const current = session(point.date);
    if (current !== day) {
      reference = last;
      day = current;
    }
    if (Number.isFinite(point.close)) last = point.close;
    return reference;
  });
}

export function priceChange(close: number | null | undefined, previous: number | null | undefined, digits = 2) {
  if (close == null || previous == null || !Number.isFinite(close) || !Number.isFinite(previous) || previous === 0) return null;
  const move = close - previous;
  return { value: signedNumber(move, digits) + " · " + signedPercent(move / previous), tone: readingTone(move, digits) };
}

export function priceReading({ bar, unit, previous, time, candle, volume, labels, digits = 2, indicators = [] }: {
  bar: PriceBar;
  unit: string | undefined;
  previous?: number | null;
  time: string;
  candle: boolean;
  volume?: string;
  labels: { change: string; volume: string };
  digits?: number;
  indicators?: ReadingItem[];
}): Reading {
  const price = (value: number | null | undefined) => quoteValue(value, unit, { style: "figure", digits });
  const change = priceChange(quoteAmount(bar.close, unit), quoteAmount(previous, unit), digits);
  const groups = indicators.length ? [indicators] : [];
  if (candle && bar.open != null && bar.high != null && bar.low != null) {
    return {
      time,
      ohlc: {
        close: price(bar.close),
        ...(change ? { change: change.value, ...(change.tone ? { tone: change.tone } : {}) } : {}),
        open: price(bar.open), high: price(bar.high), low: price(bar.low),
        ...(volume ? { volume } : {}),
      },
      ...(groups.length ? { groups } : {}),
    };
  }
  const moves: ReadingItem[] = [
    ...(change ? [{ label: labels.change, value: change.value, ...(change.tone ? { tone: change.tone } : {}) }] : []),
    ...(volume ? [{ label: labels.volume, value: volume }] : []),
  ];
  return { time, primary: { value: price(bar.close) }, ...(moves.length || groups.length ? { groups: [moves, ...groups].filter((group) => group.length) } : {}) };
}

export function priceSlots(points: readonly PriceBar[], interval: string, localDay: (date: string) => string) {
  const minutes = /^([1-9][0-9]*)m$/.exec(interval);
  const expected = minutes ? Number(minutes[1]) * 60_000 : 0;
  return points.flatMap((point, index): Array<{ date: string; bar: PriceBar | null; index: number }> => {
    const item = { date: point.date, bar: point, index };
    if (!expected || index === 0) return [item];
    const previous = points[index - 1];
    const start = Date.parse(previous.date), end = Date.parse(point.date);
    const gap = end - start > expected && localDay(previous.date) === localDay(point.date);
    return gap ? [{ date: new Date(start + expected).toISOString(), bar: null, index: -1 }, item] : [item];
  });
}

export function priceGapConnectors(slots: readonly (number | null)[]) {
  const data: Array<[number, number | null]> = [];
  let last = -1;
  slots.forEach((value, index) => {
    if (value == null) return;
    if (last >= 0 && index - last > 1) data.push([last, slots[last]], [index, value], [index, null]);
    last = index;
  });
  return data;
}
