import type { ChartRecord } from "./chart-export";

export type ReadingTone = "up" | "down";
export type LineDash = "long" | "short" | "dash-dot" | "dot" | "dash-dot-dot";
export const LINE_DASH_PATTERNS: Record<LineDash, { chart: number[]; swatch: string }> = {
  long: { chart: [8, 4], swatch: "7 4" },
  short: { chart: [3, 3], swatch: "3 2" },
  "dash-dot": { chart: [8, 3, 2, 3], swatch: "6 2 2 2" },
  dot: { chart: [2, 3], swatch: "2 3" },
  "dash-dot-dot": { chart: [8, 3, 2, 3, 2, 3], swatch: "5 2 2 2 2 2" },
};
export type ReadingKey = {
  colour: string;
  dashed?: boolean;
  dotted?: boolean;
  dash?: LineDash;
  kind?: "line" | "bar" | "area";
};
export type ReadingItem = {
  label: string;
  value: string;
  tone?: ReadingTone;
  key?: ReadingKey;
  detail?: string;
};
export type Reading = {
  time: string;
  flag?: string;
  primary?: Omit<ReadingItem, "label"> & { label?: string };
  groups?: ReadingItem[][];
  spoken?: ReadingItem[][];
  ohlc?: { close: string; change?: string; tone?: ReadingTone; open: string; high: string; low: string; volume?: string };
  more?: number;
};
export type ReadingMark = { value: number; colour: string; xAxisIndex?: number; yAxisIndex?: number };
export type ReadingContext = { grid?: number };

export type ChartReadout = {
  positions: readonly number[];
  read: (position: number, context?: ReadingContext) => Reading | null;
  latest: string;
  gap?: (position: number) => boolean;
  observationCount?: number;
  gridIndexes?: readonly number[];
  records?: (position: number) => ChartRecord[];
  marks?: (position: number) => ReadingMark[];
};

export type ReadingLocale = "zh" | "en";
export type ReadingVariant = "card" | "strip";

const COPY = {
  zh: { open: "开", high: "高", low: "低", close: "收", volume: "量", more: (count: number) => "另 " + count + " 项" },
  en: { open: "Open", high: "High", low: "Low", close: "Close", volume: "Volume", more: (count: number) => count + " more" },
} as const;

export const READING_ROW_LIMIT = { card: 3, strip: 2 } as const;
export const READING_CELL_LIMIT = { card: 4, strip: 0 } as const;

function documentLocale(): ReadingLocale {
  return typeof document !== "undefined" && document.documentElement.dataset.locale === "zh" ? "zh" : "en";
}

export type ReadingNode = {
  tag: "div" | "span" | "dl" | "dt" | "dd" | "i" | "svg" | "path";
  attrs: Array<[name: string, value: string]>;
  children: Array<ReadingNode | string>;
};

const node = (tag: ReadingNode["tag"], attrs: ReadingNode["attrs"], ...children: Array<ReadingNode | string | false | undefined>): ReadingNode =>
  ({ tag, attrs, children: children.filter((child): child is ReadingNode | string => child !== false && child !== undefined && child !== "") });

const COLOUR = /^(#[0-9a-f]{3,8}|(rgb|hsl)a?\([\d\s.,%/]+\)|var\(--[\w-]+\))$/i;

function key(swatch: ReadingKey | undefined) {
  if (!swatch) return undefined;
  const attrs: ReadingNode["attrs"] = [["class", "mx-reading-key"]];
  if (!swatch.dash) {
    if (swatch.dashed) attrs.push(["data-dashed", ""]);
    if (swatch.dotted) attrs.push(["data-dotted", ""]);
    if (swatch.kind && swatch.kind !== "line") attrs.push(["data-kind", swatch.kind]);
  }
  if (COLOUR.test(swatch.colour.trim())) attrs.push(["style", "--key:" + swatch.colour.trim()]);
  attrs.push(["aria-hidden", "true"]);
  return swatch.dash
    ? node("svg", [...attrs, ["width", "18"], ["height", "4"]],
      node("path", [["d", "M0 2h18"], ["stroke-dasharray", LINE_DASH_PATTERNS[swatch.dash].swatch]]))
    : node("i", attrs);
}

function tone(value: ReadingTone | undefined): ReadingNode["attrs"] {
  return value ? [["data-tone", value]] : [];
}

function row(item: ReadingItem) {
  return node("div", [["class", "mx-reading-row"]],
    node("dt", [], key(item.key), item.label),
    node("dd", tone(item.tone), item.value, item.detail && node("span", [["class", "mx-reading-detail"]], item.detail)));
}

export function readingTree(reading: Reading, variant: ReadingVariant = "card", locale: ReadingLocale = documentLocale()): ReadingNode {
  const copy = COPY[locale];
  const ohlc = reading.ohlc;
  const primary = ohlc
    ? node("div", [["class", "mx-reading-primary"]],
      node("span", [["class", "mx-reading-label"]], copy.close),
      node("span", [["class", "mx-reading-value"]], ohlc.close),
      ohlc.change && node("span", [["class", "mx-reading-detail"], ...tone(ohlc.tone)], ohlc.change))
    : reading.primary && node("div", [["class", "mx-reading-primary"], ...tone(reading.primary.tone)],
      (reading.primary.label || reading.primary.key) && node("span", [["class", "mx-reading-label"]], key(reading.primary.key), reading.primary.label),
      node("span", [["class", "mx-reading-value"]], reading.primary.value),
      reading.primary.detail && node("span", [["class", "mx-reading-detail"]], reading.primary.detail));
  const limit = ohlc ? READING_CELL_LIMIT[variant]
    : READING_ROW_LIMIT[variant] + (variant === "strip" && !reading.primary ? 1 : 0);
  let room = limit;
  let hidden = reading.more ?? 0;
  const groups = (reading.groups ?? []).flatMap((group) => {
    const shown = group.slice(0, Math.max(0, room));
    room -= shown.length;
    hidden += group.length - shown.length;
    return shown.length
      ? [node("dl", [["class", "mx-reading-group"], ...(ohlc ? [["data-columns", "2"] as [string, string]] : [])], ...shown.map(row))]
      : [];
  });
  return node("div", [["class", "mx-reading"], ["data-variant", variant]],
    node("div", [["class", "mx-reading-head"]],
      node("span", [["class", "mx-reading-time"]], reading.time),
      reading.flag && node("span", [["class", "mx-reading-flag"]], reading.flag)),
    primary,
    ohlc && node("dl", [["class", "mx-reading-ohlc"]],
      row({ label: copy.open, value: ohlc.open }),
      row({ label: copy.high, value: ohlc.high }),
      row({ label: copy.low, value: ohlc.low }),
      ohlc.volume && row({ label: copy.volume, value: ohlc.volume })),
    ...groups,
    hidden > 0 && node("div", [["class", "mx-reading-more"]], copy.more(hidden)));
}

export function readingText(reading: Reading, locale: ReadingLocale = documentLocale()): string {
  const copy = COPY[locale];
  const line = (...parts: Array<string | undefined>) => parts.filter(Boolean).join(" ");
  const ohlc = reading.ohlc;
  return [
    reading.time,
    ...(ohlc ? [
      line(copy.close, ohlc.close, ohlc.change),
      line(copy.open, ohlc.open),
      line(copy.high, ohlc.high),
      line(copy.low, ohlc.low),
      ...(ohlc.volume ? [line(copy.volume, ohlc.volume)] : []),
    ] : reading.primary ? [line(reading.primary.label, reading.primary.value, reading.primary.detail)] : []),
    ...(reading.spoken ?? reading.groups ?? []).flat().map((item) => line(item.label, item.value, item.detail)),
    ...(reading.more ? [copy.more(reading.more)] : []),
    ...(reading.flag ? [reading.flag] : []),
  ].filter(Boolean).join("\n");
}

export function closestChartPosition(positions: readonly number[], target: number) {
  let lo = 0, hi = positions.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (positions[mid] < target) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && (lo === positions.length || target - positions[lo - 1] < positions[lo] - target)) return lo - 1;
  return lo < positions.length ? lo : -1;
}

