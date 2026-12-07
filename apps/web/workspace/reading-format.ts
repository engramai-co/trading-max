import type { Locale } from "@/components/locale-provider";
import { numeric } from "@/lib/numeric";
import { compact } from "@/workspace/data";
import type { Reading, ReadingItem, ReadingTone } from "./chart-readout";

import { MINUS } from "./reading-figures";
export { MINUS } from "./reading-figures";

const fixedFormats = new Map<number, Intl.NumberFormat>();
export function fixed(value: unknown, digits = 2) {
  const n = numeric(value);
  if (n == null) return "—";
  let format = fixedFormats.get(digits);
  if (!format) {
    format = new Intl.NumberFormat("en-GB", { minimumFractionDigits: digits, maximumFractionDigits: digits });
    fixedFormats.set(digits, format);
  }
  const text = format.format(Math.abs(n));
  return (n < 0 && Number(text.replace(/,/g, "")) !== 0 ? MINUS : "") + text;
}

export function readingTone(value: unknown, digits = 2): ReadingTone | undefined {
  const n = numeric(value);
  if (n == null) return undefined;
  const rounded = Number(n.toFixed(digits));
  return rounded > 0 ? "up" : rounded < 0 ? "down" : undefined;
}

function signed(text: string, tone: ReadingTone | undefined) {
  return tone === "up" ? "+" + text : text;
}

export function pounds(value: unknown, digits = 2) {
  const n = numeric(value);
  if (n == null) return "—";
  const text = "£" + fixed(Math.abs(n), digits);
  return readingTone(n, digits) === "down" ? MINUS + text : text;
}

export function signedPounds(value: unknown, digits = 2) {
  return signed(pounds(value, digits), readingTone(value, digits));
}

export function signedPercent(value: unknown, digits = 2) {
  const n = numeric(value);
  if (n == null) return "—";
  return signed(fixed(n * 100, digits) + "%", readingTone(n * 100, digits));
}

export function plainPercent(value: unknown, digits = 2) {
  const n = numeric(value);
  return n == null ? "—" : fixed(n * 100, digits) + "%";
}

export function signedPoints(fraction: unknown, digits = 2) {
  const n = numeric(fraction);
  if (n == null) return "—";
  return signed(fixed(n * 100, digits) + " pp", readingTone(n * 100, digits));
}

export function signedNumber(value: unknown, digits = 2) {
  return signed(fixed(value, digits), readingTone(value, digits));
}

export function volume(value: unknown, locale: Locale) {
  return compact(value, locale);
}

export function telling(values: Array<number | null | undefined>, base = 2) {
  const shown = values.filter((value): value is number => value != null && Number.isFinite(value));
  const distinct = (digits: number) => new Set(shown.map((value) => value.toFixed(digits))).size;
  return shown.length > 1 && distinct(base) < distinct(base + 1) ? base + 1 : base;
}

export function comparisonFigures(
  lines: Array<{ item: ReadingItem; change: number | null | undefined }>,
  difference?: string,
): Pick<Reading, "primary" | "groups"> {
  const shown = lines.filter((line) => line.change != null);
  const [lead, ...others] = shown;
  if (!lead) return {};
  const gap = difference && lines.length === 2 && shown.length === 2 ? lead.change! - others[0].change! : null;
  const rows: ReadingItem[] = [
    ...others.map((line) => line.item),
    ...(gap == null ? [] : [{ label: difference!, value: signedPoints(gap), tone: readingTone(gap * 100) }]),
  ];
  return { primary: lead.item, ...(rows.length ? { groups: [rows] } : {}) };
}

