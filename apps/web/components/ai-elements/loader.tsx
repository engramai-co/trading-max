// SPDX-License-Identifier: Apache-2.0
// Copyright 2023 Vercel, Inc.
// Copyright 2026 Engram
import type { ComponentProps } from "react";
import { CircleDot, LoaderCircle } from "lucide-react";
import { cn } from "@/lib/utils";

export type LoaderProps = Omit<ComponentProps<"span">, "children"> & {
  size?: number;
};

export function Loader({ size = 16, className, ...props }: LoaderProps) {
  return (
    <span
      data-slot="ai-loader"
      aria-hidden="true"
      className={cn("inline-flex shrink-0 items-center justify-center", className)}
      {...props}
    >
      <LoaderCircle
        size={size}
        aria-hidden="true"
        className="shrink-0 motion-reduce:hidden motion-safe:animate-assistant-spin"
      />
      <CircleDot
        size={size}
        aria-hidden="true"
        className="hidden shrink-0 motion-reduce:inline-block"
      />
    </span>
  );
}
