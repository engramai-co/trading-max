import { cn } from "@/lib/utils";
import { useCopy } from "./foundation";

const floorClass = "mx-valuation-floor block [.mx-financial-table_&]:whitespace-normal";

export function ValuationFloorNote({ adjustment = 0, pending, className }: { adjustment?: number; pending?: boolean; className?: string }) {
  const t = useCopy();
  const label = t("股权估值为负，按零计", "Negative equity value floored at zero");
  if (adjustment > 0) return <span className={cn(floorClass, className)}>{label}</span>;
  // The live readout measures the translation even before the preview returns.
  return pending === undefined ? null : <span className={cn(floorClass,
    "data-label:before:invisible data-label:before:[content:attr(data-label)] data-label:not-data-pending:[block-size:0] data-label:not-data-pending:overflow-hidden",
    className)} aria-hidden="true"
    data-label={label} data-pending={pending || undefined} />;
}
