import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

type AlertProps = ComponentProps<"div"> & { tone?: "neutral" | "good" | "warn" | "bad" };

export function Alert({ className, tone = "neutral", ...props }: AlertProps) {
  return <div data-slot="alert" role="alert" className={cn("mx-notice flex items-start gap-mx-sm rounded-(--radius-tooltip) py-[13px] px-[15px] text-xs/[1.8]",
    "[&_svg]:shrink-0 [&_svg]:mt-px", `mx-notice-${tone}`,
    tone === "neutral" && "text-[var(--mx-muted)] bg-(--mx-soft)",
    tone === "good" && "text-foreground bg-(--mx-soft)",
    (tone === "warn" || tone === "bad") && "text-warning bg-muted supports-[background:color-mix(in_srgb,black,white)]:bg-[color-mix(in_srgb,var(--warning)_8%,var(--card))]",
    className,
  )} {...props} />;
}
