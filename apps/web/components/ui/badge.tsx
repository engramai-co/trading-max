"use client";

import { useRender } from "@base-ui/react/use-render";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const warningBadgeClass = "text-warning bg-muted supports-[background:color-mix(in_srgb,black,white)]:bg-[color-mix(in_srgb,var(--warning)_10%,var(--card))]";

const badgeVariants = cva([
  "mx-tag inline-flex items-center gap-1 whitespace-nowrap px-[7px] py-[4px] rounded-(--radius-control) bg-muted text-(color:--mx-muted) [&_svg]:flex-none",
  "text-[0.75rem] leading-[1.4] font-medium [.mx-metric-label_&]:py-px [.mx-money-event_&]:py-0",
  "phone-viewport:in-[.mx-page]:text-(length:--mx-text-label) phone-viewport:in-[.mx-page]:leading-[1.5]",
].join(" "), {
  variants: {
    tone: {
      neutral: "mx-tag-neutral",
      good: "mx-tag-good text-foreground",
      warn: "mx-tag-warn " + warningBadgeClass,
      bad: "mx-tag-bad " + warningBadgeClass,
    },
  },
  defaultVariants: { tone: "neutral" },
});

export function Badge({ className, tone, render, ...props }: useRender.ComponentProps<"span"> & VariantProps<typeof badgeVariants>) {
  return useRender({
    defaultTagName: "span",
    render,
    props: { ...props, className: cn(badgeVariants({ tone }), className) },
    state: { slot: "badge" },
  });
}
