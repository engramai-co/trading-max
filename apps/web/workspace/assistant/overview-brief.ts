import type { Scope } from "@/lib/portfolio/nav";

export function overviewBriefHeadline({
  scope,
  objectLabel,
  asOfLabel,
}: {
  scope: Scope;
  objectLabel: string;
  asOfLabel?: string | null;
}): string {
  if (!asOfLabel) return objectLabel;
  return scope === "total" ? asOfLabel : `${objectLabel} · ${asOfLabel}`;
}
