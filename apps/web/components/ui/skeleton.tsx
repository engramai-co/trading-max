import { cn } from "@/lib/utils"

function Skeleton({ as: Element = "div", className, ...props }: React.ComponentProps<"div"> & { as?: "div" | "span" }) {
  return (
    <Element
      data-slot="skeleton"
      aria-hidden="true"
      className={cn("invisible animate-[tm-reveal-read-placeholder_0s_150ms_forwards]", className)}
      {...props}
    />
  )
}

export { Skeleton }
