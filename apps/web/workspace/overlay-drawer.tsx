"use client";

import { Drawer, DrawerClose, DrawerContent, DrawerTitle } from "@/components/ui/drawer";
import { useOverlaySurface, type OverlayProps } from "./overlay";

export default function DrawerOverlay(props: OverlayProps) {
  const { state, surface, heading, dismissOutside } = useOverlaySurface(props, DrawerTitle, DrawerClose);
  return <Drawer {...state} showSwipeHandle disablePointerDismissal={dismissOutside}>
    <DrawerContent {...surface}>{heading}</DrawerContent>
  </Drawer>;
}
