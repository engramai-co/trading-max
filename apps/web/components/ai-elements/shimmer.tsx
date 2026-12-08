"use client";

import type { CSSProperties, ElementType } from "react";
import { memo } from "react";
import { cn } from "@/lib/utils";

export interface ShimmerProps {
  children: string;
  as?: ElementType;
  className?: string;
  duration?: number;
}

function ShimmerComponent({
  children,
  as: Component = "p",
  className,
  duration,
}: ShimmerProps) {
  const style =
    duration !== undefined
      ? ({ "--mx-shimmer-duration": `${duration}s` } as CSSProperties)
      : undefined;

  return (
    <Component
      data-slot="ai-shimmer"
      className={cn("mx-assistant-shimmer relative inline-block", className)}
      style={style}
    >
      {children}
    </Component>
  );
}

export const Shimmer = memo(ShimmerComponent);
