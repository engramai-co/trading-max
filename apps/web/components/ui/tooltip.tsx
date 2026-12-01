"use client"

import { Tooltip as TooltipPrimitive } from "@base-ui/react/tooltip"
import { floatingPositionClass, floatingSurfaceClass } from "./overlay-styles";
import { cn } from "@/lib/utils"

export const overlayHoverDelay = 250
export const overlayCloseDelay = 100

function TooltipProvider({
  delay = 0,
  ...props
}: TooltipPrimitive.Provider.Props) {
  return (
    <TooltipPrimitive.Provider
      data-slot="tooltip-provider"
      delay={delay}
      {...props}
    />
  )
}

function Tooltip({ ...props }: TooltipPrimitive.Root.Props) {
  return <TooltipPrimitive.Root data-slot="tooltip" {...props} />
}

function TooltipTrigger({ ...props }: TooltipPrimitive.Trigger.Props) {
  return <TooltipPrimitive.Trigger data-slot="tooltip-trigger" {...props} />
}

function TooltipContent({
  className,
  container,
  side = "top",
  sideOffset = 4,
  align = "center",
  alignOffset = 0,
  children,
  ...props
}: TooltipPrimitive.Popup.Props & { container?: TooltipPrimitive.Portal.Props["container"] } &
  Pick<
    TooltipPrimitive.Positioner.Props,
    "align" | "alignOffset" | "side" | "sideOffset"
  >) {
  return (
    <TooltipPrimitive.Portal container={container}>
      <TooltipPrimitive.Positioner
        align={align}
        alignOffset={alignOffset}
        side={side}
        sideOffset={sideOffset}
        className={floatingPositionClass}
      >
        <TooltipPrimitive.Popup
          role="tooltip"
          data-slot="tooltip-content"
          className={cn(
            floatingSurfaceClass,
            "tm-tooltip w-max [max-inline-size:min(280px,var(--available-width,280px))] px-mx-sm py-mx-xs rounded-(--radius-tooltip)",
            "text-xs/[1.45] font-medium tabular-nums wrap-anywhere",
            "[&_kbd]:inline-flex [&_kbd]:items-center [&_kbd]:justify-center [&_kbd]:min-w-[18px] [&_kbd]:ms-2",
            "[&_kbd]:px-1 [&_kbd]:py-0 [&_kbd]:border [&_kbd]:border-border [&_kbd]:rounded-[4px] [&_kbd]:text-muted-foreground",
            "[&_kbd]:[font-family:inherit] [&_kbd]:text-xs/[16px]",
            className
          )}
          {...props}
        >
          {children}
        </TooltipPrimitive.Popup>
      </TooltipPrimitive.Positioner>
    </TooltipPrimitive.Portal>
  )
}

export { Tooltip, TooltipTrigger, TooltipContent, TooltipProvider }
