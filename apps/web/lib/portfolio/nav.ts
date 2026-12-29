import type { NavPoint } from "@/lib/types";
import { numeric } from "@/lib/numeric";
export type Range =
  | "1D"
  | "1W"
  | "1M"
  | "3M"
  | "6M"
  | "YTD"
  | "1Y"
  | "2Y"
  | "ALL";

export type Scope = "total" | "invest" | "isa" | "household" | "cfd";

function snapshotTime(date: string) {
  const offsetless = /^\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/;
  return Date.parse(offsetless.test(date) ? date.replace(/[t ]/, "T") + "Z" : date);
}

export function inRange<T extends { date: string }>(
  data: T[],
  range: Range,
): T[] {
  const sorted = data
    .map((point) => ({ point, time: snapshotTime(point.date) }))
    .filter(({ time }) => Number.isFinite(time))
    .sort((a, b) => a.time - b.time);
  if (!sorted.length) return [];
  if (range === "ALL") return sorted.map(({ point }) => point);
  const { point, time: latest } = sorted[sorted.length - 1];
  if (range === "1D") {
    const day = point.date.slice(0, 10);
    return sorted.filter((p) => p.point.date.slice(0, 10) === day).map((p) => p.point);
  }
  if (range === "YTD") {
    const start = Date.UTC(new Date(latest).getUTCFullYear(), 0, 1);
    return sorted.filter(({ time }) => time >= start).map((p) => p.point);
  }
  const days =
    range === "1W"
      ? 7
      : range === "1M"
        ? 30
        : range === "3M"
          ? 90
          : range === "6M"
            ? 183
            : range === "2Y"
              ? 730
              : 365;
  return sorted.filter(({ time }) => latest - time <= days * 86400000).map((p) => p.point);
}

export function navNumber(
  point: NavPoint | undefined,
  scope: Scope,
  metric = "",
): number | null {
  return point ? numeric(point[(scope + metric) as keyof NavPoint]) : null;
}

export function observedNav(data: NavPoint[], scope: Scope, metric = "") {
  const rows = data.filter((point) => !point.intraday);
  const first = rows.findIndex((point) => navNumber(point, scope, metric) != null);
  const last = rows.findLastIndex((point) => navNumber(point, scope, metric) != null);
  return first < 0 ? [] : rows.slice(first, last + 1);
}

export function periodReturn(start: unknown, end: unknown): number | null {
  const a = numeric(start),
    b = numeric(end);
  return a == null || b == null || a <= -1 ? null : (1 + b) / (1 + a) - 1;
}

export function difference(start: unknown, end: unknown) {
  const a = numeric(start),
    b = numeric(end);
  return a == null || b == null ? null : b - a;
}
