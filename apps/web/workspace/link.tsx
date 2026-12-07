"use client";

import NextLink from "next/link";
import { forwardRef, type ComponentProps } from "react";
import { useBuildNavigation } from "@/ui/publication-provider";

const Link = forwardRef<HTMLAnchorElement, ComponentProps<typeof NextLink>>(function WorkspaceLink(props, ref) {
  const navigateBuild = useBuildNavigation();
  const href = typeof props.href === "string" ? props.href : null;
  return <NextLink {...props} ref={ref}
    onNavigate={(event) => {
      let prevented = false;
      props.onNavigate?.({ preventDefault() { prevented = true; event.preventDefault(); } });
      if (!prevented && href && (!props.target || props.target === "_self")) {
        navigateBuild?.(href, event.preventDefault);
      }
    }} />;
});
export default Link;
