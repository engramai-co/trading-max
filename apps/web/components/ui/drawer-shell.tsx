"use client"

import { useCallback, type ComponentProps } from "react"
import { cn } from "@/lib/utils"
import { modalSurfaceClass } from "./overlay-styles"

export const drawerViewportClass = "tm-drawer-viewport fixed inset-0 z-(--z-dialog) pointer-events-none"
export const drawerContentClass = "tm-drawer-content flex min-h-0 flex-col pb-[env(safe-area-inset-bottom)]"
export const drawerTitleClass = "text-base font-medium text-foreground"

export const drawerBackdropClass = [
  "tm-drawer-backdrop [&:not([data-starting-style],[data-ending-style])]:opacity-[calc(1-var(--drawer-swipe-progress,0))]",
  "data-swiping:[transition:none] data-swiping:data-ending-style:[transition:none] motion-reduce:data-swiping:[transition:none]",
  "data-starting-style:data-resume-open:opacity-100",
].join(" ")

export const drawerPopupClass = [
  modalSurfaceClass,
  "tm-overlay-drawer inset-x-0 top-auto border",
  "[&:not(:is(.mx-help-sheet,.mx-reading-sheet))]:bottom-[var(--tm-keyboard-inset,0px)]",
  "[&:not(:is(.mx-help-sheet,.mx-reading-sheet))]:max-h-[var(--tm-drawer-available,100dvh)]",
  "[border-radius:var(--radius-dialog)_var(--radius-dialog)_0_0] pointer-events-auto [transform:translateY(var(--drawer-swipe-movement-y,0px))]",
  "[&:is([data-starting-style]:not([data-resume-open]),[data-ending-style])]:[transform:translateY(100%)]",
  "motion-reduce:[&:is([data-starting-style]:not([data-resume-open]),[data-ending-style])]:[transform:none]",
  "data-swiping:[transition:none] data-swiping:data-ending-style:[transition:none] motion-reduce:data-swiping:[transition:none]",
  "data-starting-style:data-resume-open:opacity-100",
].join(" ")

export function useDrawerViewport() {
  return useCallback((element: HTMLDivElement | null) => {
    const viewport = window.visualViewport
    if (!element || !viewport) return
    const update = () => {
      const bottom = Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop)
      element.style.setProperty("--tm-keyboard-inset", `${bottom}px`)
      element.style.setProperty("--tm-drawer-available", `${viewport.height}px`)
    }
    update()
    viewport.addEventListener("resize", update)
    viewport.addEventListener("scroll", update)
    return () => {
      viewport.removeEventListener("resize", update)
      viewport.removeEventListener("scroll", update)
    }
  }, [])
}

export function DrawerSwipeHandle({ className, ...props }: ComponentProps<"div">) {
  return (
    <div
      data-slot="drawer-swipe-handle"
      aria-hidden="true"
      className={cn(
        "tm-drawer-handle grid flex-none place-items-center min-h-[16px] touch-none cursor-grab",
        "after:h-[4px] after:w-[40px] after:rounded-(--radius-control) after:bg-switch-off after:content-['']",
        className
      )}
      {...props}
    />
  )
}
