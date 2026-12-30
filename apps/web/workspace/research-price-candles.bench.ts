import { test } from "vitest";
import { candleValues, priceSlots, type PriceBar } from "./research-price-candles";

const start = Date.UTC(2025, 0, 1);
const points = Array.from({ length: 50_000 }, (_, index): PriceBar => {
  const date = new Date(start + (index + Math.floor(index / 1000)) * 300_000).toISOString();
  const close = 100 + Math.sin(index / 20);
  return { date, open: 100, close, high: 102, low: 98, volume: 200, sma20: null, sma50: null, sma200: null };
});
const day = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", dateStyle: "short" });

test("prepare 50k five-minute candles with missing intervals", async ({ bench }) => {
  await bench("OHLC and time slots", () => {
    const bars = candleValues(points);
    const slots = priceSlots(points, "5m", date => day.format(new Date(date)));
    slots.map(slot => slot.bar ? bars[slot.index] : [null, null, null, null]);
  }).run();
});
