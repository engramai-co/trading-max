"use client";

import { Drawer, DrawerClose, DrawerContent, DrawerTitle } from "@/components/ui/drawer";
import { useOverlaySurface, type OverlayProps } from "./overlay";

export default function DrawerOverlay({ resumeOpen, onOpenChangeComplete, ...props }: OverlayProps & {
  resumeOpen: boolean;
  onOpenChangeComplete: () => void;
}) {
  const { state, surface, heading, dismissOutside } = useOverlaySurface(props, DrawerTitle, DrawerClose);
  return <Drawer {...state} showSwipeHandle disablePointerDismissal={dismissOutside}
    onOpenChangeComplete={open => {
      if (open) onOpenChangeComplete();
      else state.onOpenChangeComplete(false);
    }}
  >
    <DrawerContent {...surface} resumeOpen={resumeOpen}>{heading}</DrawerContent>
  </Drawer>;
}
