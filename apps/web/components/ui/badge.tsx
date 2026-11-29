"use client";

import { useRender } from "@base-ui/react/use-render";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const warningBadgeClass = "text-warning bg-muted supports-[background:color-mix(in_srgb,black,white)]:bg-[color-mix(in_srgb,var(--warning)_10%,var(--card))]";

const badgeVariants = cva("mx-tag items-center gap-1 px-[7px] rounded-(--radius-control) bg-muted text-(color:--mx-muted) [&_svg]:flex-none", {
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
