"use client";

import { buttonVariants } from "@/components/ui/button";
import { Tip } from "./foundation";
import type { LucideIcon } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, type ReactElement, type ReactNode } from "react";

export const shellFocus = "focus-visible:[outline:2px_solid_var(--ring)]! focus-visible:outline-offset-2! forced-colors:focus-visible:outline-[Highlight]!";

export const skipLink = [
  "mx-skip fixed top-[max(12px,var(--shell-safe-top))] left-[max(94px,var(--shell-safe-left))] z-(--z-skip-link)",
  "rounded-(--radius-tooltip) bg-card px-[20px] py-[12px]",
  "[transform:translateY(calc(-150%-var(--shell-safe-top)))] focus:transform-none focus:outline-offset-2",
  "dock-viewport:left-[max(12px,calc(var(--shell-safe-left)+4px))]",
].join(" ");

const navigationLink = [
  shellFocus,
  "z-[1] rounded-(--radius-tooltip)! text-sidebar-foreground!",
  "[&[aria-current]]:bg-sidebar-accent! [&[aria-current]]:bg-clip-border! [&[aria-current]]:text-sidebar-accent-foreground!",
  "group-data-[indicator]/nav:[&[aria-current]]:bg-transparent!",
  "group-data-[indicator]/nav:[&[aria-current]:hover]:bg-transparent! group-data-[indicator]/nav:[&[aria-current]:active]:bg-transparent!",
  "forced-colors:group-data-[indicator]/nav:[&[aria-current]]:border-[ButtonText]!",
  "motion-safe:in-[.mx-nav-group]:active:scale-none! motion-safe:in-[.mx-nav-group]:active:[&_.mx-nav-icon]:[transform:scale(0.96)]",
].join(" ");

export const railLink = buttonVariants({
  variant: "ghost",
  size: "icon",
  className: "mx-nav-link flex! self-center h-[48px]! w-[48px]! min-w-[48px]! p-0! in-[.mx-nav-group]:mx-auto in-[.mx-nav-group]:my-[4px] " + navigationLink,
});

export const mobileDockLink = buttonVariants({
  variant: "ghost",
  className: [
    "mx-mobile-dock-link",
    navigationLink,
    "[&[aria-current]]:font-semibold!",
    "dock-viewport:min-w-0 dock-viewport:flex-col dock-viewport:whitespace-normal dock-viewport:text-center dock-viewport:gap-[4px]! dock-viewport:min-h-[56px]! dock-viewport:px-0! dock-viewport:py-[5px]! dock-viewport:text-[0.75rem]! dock-viewport:leading-[1rem]! dock-viewport:touch-manipulation",
    "landscape-dock:gap-[2px]! landscape-dock:min-h-[44px]! landscape-dock:[padding-block:0]!",
  ].join(" "),
});

export function NavigationHint({ label, children }: { label: ReactNode; children: ReactElement<Record<string, unknown>> }) {
  return <Tip label={label} position="right" offset={12} describes={false} decorative>
    {children}
  </Tip>;
}

export function NavigationIcon({ icon: Glyph }: { icon: LucideIcon }) {
  return <span className="mx-nav-icon grid [inline-size:24px] [block-size:24px] shrink-0 place-items-center">
    <Glyph size={20} aria-hidden="true" />
  </span>;
}

// Share one interruptible background across the vertical rail and mobile dock.
// Measure only the active link, never charts or every scroll frame.
export function NavigationGroup({ activeHref, children, dock = false }: { activeHref?: string; children: ReactNode; dock?: boolean }) {
  const group = useRef<HTMLDivElement>(null);
  const indicator = useRef<HTMLSpanElement>(null);
  const previous = useRef<{ href: string; left: number; top: number; width: number; height: number } | null>(null);
  const pointerRoute = useRef(false);
  useEffect(() => {
    const reset = () => {
      pointerRoute.current = false;
      if (group.current) delete group.current.dataset.motion;
    };
    window.addEventListener("popstate", reset);
    return () => window.removeEventListener("popstate", reset);
  }, []);
  useLayoutEffect(() => {
    const active = group.current?.querySelector<HTMLAnchorElement>('[aria-current="page"]');
    const element = indicator.current;
    if (!active || !element || !activeHref) {
      previous.current = null;
      pointerRoute.current = false;
      if (group.current) {
        delete group.current.dataset.indicator;
        delete group.current.dataset.motion;
      }
      return;
    }
    const bounds = () => ({ left: active.offsetLeft, top: active.offsetTop, width: active.offsetWidth, height: active.offsetHeight });
    const box = bounds();
    const place = (next: ReturnType<typeof bounds>) => {
      const transform = `translate(${next.left}px, ${next.top}px)`;
      element.style.transform = transform;
      element.style.width = `${next.width}px`;
      element.style.height = `${next.height}px`;
      return transform;
    };
    const old = previous.current;
    const start = getComputedStyle(element).transform;
    element.getAnimations().forEach((animation) => animation.cancel());
    const target = place(box);
    group.current!.dataset.indicator = "true";
    const motion = pointerRoute.current;
    if (!motion) delete group.current!.dataset.motion;
    if (motion && old && old.href !== activeHref) {
      element.animate([{ transform: start }, { transform: target }], {
        duration: 150, easing: "cubic-bezier(.16,1,.3,1)",
      });
    }
    previous.current = { href: activeHref, ...box };
    pointerRoute.current = false;
    const observer = new ResizeObserver(() => {
      const next = bounds();
      if (previous.current?.left === next.left && previous.current?.top === next.top && previous.current?.width === next.width && previous.current?.height === next.height) return;
      element.getAnimations().forEach((animation) => animation.cancel());
      place(next);
      previous.current = { href: activeHref, ...next };
    });
    observer.observe(group.current!);
    return () => observer.disconnect();
  }, [activeHref]);
  return <div className={dock
      ? "mx-nav-group group/nav relative flow-root dock-viewport:grid dock-viewport:min-w-0 dock-viewport:flex-[1] dock-viewport:grid-cols-[repeat(auto-fit,minmax(min(100%,2.875rem),1fr))] dock-viewport:gap-[4px] narrow-english-dock:gap-0"
      : "mx-nav-group group/nav relative flow-root"} ref={group}
    onClickCapture={(event) => {
      const link = (event.target as HTMLElement).closest("a");
      // Reduced motion never arms the slide. Deciding here, before the route
      // renders, keeps the measurement below from starting it.
      pointerRoute.current = Boolean(link && !link.hasAttribute("aria-current") && event.detail > 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey)
        && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (pointerRoute.current) event.currentTarget.dataset.motion = "pointer";
      else delete event.currentTarget.dataset.motion;
    }}
    onKeyDownCapture={(event) => { pointerRoute.current = false; delete event.currentTarget.dataset.motion; }}>
    <span ref={indicator} className="mx-nav-indicator pointer-events-none invisible absolute inset-x-0 top-0 rounded-(--radius-tooltip) bg-sidebar-accent group-data-[indicator]/nav:visible" aria-hidden="true" />
    {children}
  </div>;
}
