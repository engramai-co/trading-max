import { panelClass } from "@/ui/workspace-primitives";
import type { ComponentPropsWithoutRef } from "react";
import { cn } from "@/lib/utils";

type CardProps = ComponentPropsWithoutRef<"article"> & {
  as?: "article" | "section" | "div";
  appearance?: "panel" | "plain";
};

export function Card({ as: Root = "article", appearance = "panel", className, ...props }: CardProps) {
  return <Root data-slot="card" className={cn(appearance === "panel" && panelClass, className)} {...props} />;
}
