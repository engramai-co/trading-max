export const MINUS = "\u2212";

export function minus(text: string) {
  return text.replace(/(^|[\s(+])-(?=[\d.£$€¥])/g, "$1" + MINUS).replace(/^-/, MINUS);
}

export function epsFigure(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return "—";
  return minus(value.toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 3 }));
}

