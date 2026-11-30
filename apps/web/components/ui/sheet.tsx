"use client"

import * as React from "react"
import { Dialog as SheetPrimitive } from "@base-ui/react/dialog"
import { cn } from "@/lib/utils"
import { backdropClass, modalLayerClass, modalSurfaceClass } from "./overlay-styles"

import { Button } from "@/components/ui/button"
import { XIcon } from "lucide-react"

function Sheet({ ...props }: SheetPrimitive.Root.Props) {
  return <SheetPrimitive.Root data-slot="sheet" {...props} />
}

function SheetTrigger({ ...props }: SheetPrimitive.Trigger.Props) {
  return <SheetPrimitive.Trigger data-slot="sheet-trigger" {...props} />
}

function SheetClose({ ...props }: SheetPrimitive.Close.Props) {
  return <SheetPrimitive.Close data-slot="sheet-close" {...props} />
}

function SheetPortal({ className, ...props }: SheetPrimitive.Portal.Props) {
  return (
    <SheetPrimitive.Portal
      className={typeof className === "function"
        ? (state) => cn(modalLayerClass, className(state))
        : cn(modalLayerClass, className)}
      data-slot="sheet-portal"
      {...props}
    />
  )
}

function SheetOverlay({ className, ...props }: SheetPrimitive.Backdrop.Props) {
  return (
    <SheetPrimitive.Backdrop
      data-slot="sheet-overlay"
      className={cn(
        backdropClass,
        className
      )}
      {...props}
    />
  )
}

function SheetContent({
  className,
  children,
  side = "right",
  showCloseButton = true,
  showBackdrop = true,
  ...props
}: SheetPrimitive.Popup.Props & {
  side?: "top" | "right" | "bottom" | "left"
  showCloseButton?: boolean
  showBackdrop?: boolean
}) {
  return (
    <SheetPortal>
      {showBackdrop && <SheetOverlay />}
      <SheetPrimitive.Popup
        data-slot="sheet-content"
        data-side={side}
        className={cn(
          modalSurfaceClass,
          "tm-overlay-sheet [--tm-overlay-padding:24px] inset-y-0 [&:not(.mx-exposure-sheet-docked)]:right-0 left-auto max-h-dvh border w-[min(var(--tm-overlay-width,500px),100%)] [border-radius:var(--radius-dialog)_0_0_var(--radius-dialog)]",
          "[&.mx-exposure-sheet-docked]:right-[calc(var(--mx-assistant-dock-width)+14px)] [&.mx-exposure-sheet-docked]:max-w-[calc(100%-var(--mx-assistant-dock-width)-14px)]",
          "[&:is([data-starting-style],[data-ending-style])]:[transform:translateX(24px)] motion-reduce:[&:is([data-starting-style],[data-ending-style])]:[transform:none]",
          className
        )}
        {...props}
      >
        {children}
        {showCloseButton && (
          <SheetPrimitive.Close
            data-slot="sheet-close"
            render={
              <Button
                variant="ghost"
                className="absolute top-4 right-4 bg-secondary"
                size="icon"
              />
            }
          >
            <XIcon
            />
            <span className="sr-only">Close</span>
          </SheetPrimitive.Close>
        )}
      </SheetPrimitive.Popup>
    </SheetPortal>
  )
}

const SheetSurface = SheetPrimitive.Popup

function SheetHeader({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="sheet-header"
      className={cn("flex flex-col gap-1.5 p-6", className)}
      {...props}
    />
  )
}

function SheetFooter({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="sheet-footer"
      className={cn("mt-auto flex flex-col gap-2 p-6", className)}
      {...props}
    />
  )
}

function SheetTitle({ className, ...props }: SheetPrimitive.Title.Props) {
  return (
    <SheetPrimitive.Title
      data-slot="sheet-title"
      className={cn(
        "text-base font-medium text-foreground",
        className
      )}
      {...props}
    />
  )
}

function SheetDescription({
  className,
  ...props
}: SheetPrimitive.Description.Props) {
  return (
    <SheetPrimitive.Description
      data-slot="sheet-description"
      className={cn("text-sm text-muted-foreground", className)}
      {...props}
    />
  )
}

export {
  Sheet,
  SheetTrigger,
  SheetPortal,
  SheetOverlay,
  SheetClose,
  SheetContent,
  SheetSurface,
  SheetHeader,
  SheetFooter,
  SheetTitle,
  SheetDescription,
}
