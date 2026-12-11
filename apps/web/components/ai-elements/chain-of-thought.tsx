// SPDX-License-Identifier: Apache-2.0
// Copyright 2023 Vercel, Inc.
// Copyright 2026 Engram
"use client";

import { cn } from "@/lib/utils";
import type { ReactNode } from "react";
import { memo } from "react";
import { Shimmer } from "./shimmer";

export type ChainOfThoughtStepStatus =
  | "running"
  | "awaiting_approval"
  | "confirmed"
  | "declined"
  | "complete"
  | "recovered"
  | "failed"
  | "interrupted"
  | "skipped"
  | "unavailable";

const stepToneClass: Record<ChainOfThoughtStepStatus, string> = {
  running: "text-foreground",
  awaiting_approval: "text-foreground",
  confirmed: "text-muted-foreground",
  declined: "text-muted-foreground",
  complete: "text-muted-foreground",
  recovered: "text-muted-foreground",
  failed: "text-muted-foreground",
  interrupted: "text-muted-foreground",
  skipped: "text-muted-foreground",
  unavailable: "text-muted-foreground",
};

export type ChainOfThoughtStepProps = {
  as?: "div" | "li";
  icon?: ReactNode;
  label: ReactNode;
  description?: ReactNode;
  meta?: ReactNode;
  status?: ChainOfThoughtStepStatus;
  shimmer?: boolean;
  animate?: boolean;
  className?: string;
  children?: ReactNode;
};

export const ChainOfThoughtStep = memo(function ChainOfThoughtStep({
  as = "li",
  icon,
  label,
  description,
  meta,
  status = "complete",
  shimmer = false,
  animate = false,
  className,
  children,
}: ChainOfThoughtStepProps) {
  const Tag = as;
  const title = shimmer && typeof label === "string" ? <Shimmer as="span">{label}</Shimmer> : label;

  return (
    <Tag
      data-slot="chain-of-thought-step"
      data-step-status={status}
      className={cn(
        "flex flex-wrap items-center justify-between gap-2",
        stepToneClass[status],
        animate && "motion-safe:animate-assistant-step-in",
        className,
      )}
    >
      {icon}
      <span className="min-w-0 flex-1">
        {title}
        {description ? <small>{description}</small> : null}
      </span>
      {meta}
      {children ? <div className="basis-full ps-6">{children}</div> : null}
    </Tag>
  );
});
