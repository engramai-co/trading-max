"use client";

import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { cn } from "@/lib/utils";
import { ChevronRight } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { createContext, memo, useCallback, useContext, useMemo, useState } from "react";
import { Shimmer } from "./shimmer";

export type ChainOfThoughtStepStatus =
  | "running"
  | "complete"
  | "recovered"
  | "failed"
  | "unavailable";

interface ChainOfThoughtContextValue {
  isOpen: boolean;
  setIsOpen: (open: boolean) => void;
}

const ChainOfThoughtContext = createContext<ChainOfThoughtContextValue | null>(null);

function useChainOfThought() {
  const context = useContext(ChainOfThoughtContext);
  if (!context) {
    throw new Error("ChainOfThought components must be used within ChainOfThought");
  }
  return context;
}

export type ChainOfThoughtProps = Omit<
  ComponentProps<typeof Collapsible>,
  "open" | "defaultOpen" | "onOpenChange" | "className"
> & {
  className?: string;
  open?: boolean;
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
};

export const ChainOfThought = memo(function ChainOfThought({
  className,
  open,
  defaultOpen = false,
  onOpenChange,
  children,
  ...props
}: ChainOfThoughtProps) {
  const [uncontrolledOpen, setUncontrolledOpen] = useState(defaultOpen);
  const controlled = open !== undefined;
  const isOpen = controlled ? open : uncontrolledOpen;

  const setIsOpen = useCallback(
    (next: boolean) => {
      if (!controlled) setUncontrolledOpen(next);
      onOpenChange?.(next);
    },
    [controlled, onOpenChange],
  );

  const contextValue = useMemo(
    () => ({ isOpen, setIsOpen }),
    [isOpen, setIsOpen],
  );

  return (
    <ChainOfThoughtContext.Provider value={contextValue}>
      <Collapsible
        open={isOpen}
        onOpenChange={setIsOpen}
        data-slot="chain-of-thought"
        className={cn("w-full text-[13px]/[inherit] text-muted-foreground", className)}
        {...props}
      >
        {children}
      </Collapsible>
    </ChainOfThoughtContext.Provider>
  );
});

export type ChainOfThoughtHeaderProps = ComponentProps<typeof CollapsibleTrigger>;

export const ChainOfThoughtHeader = memo(function ChainOfThoughtHeader({
  className,
  children,
  ...props
}: ChainOfThoughtHeaderProps) {
  const { isOpen } = useChainOfThought();

  return (
    <CollapsibleTrigger
      data-slot="chain-of-thought-header"
      className={cn(
        "flex min-h-10 w-fit items-center gap-1.5 text-muted-foreground pointer-coarse:min-h-11",
        "motion-safe:transition-colors motion-safe:duration-150 [@media(hover:hover)_and_(pointer:fine)]:hover:text-link",
        className,
      )}
      {...props}
    >
      <ChevronRight
        size={16}
        aria-hidden="true"
        className={cn(
          "shrink-0 motion-safe:transition-transform motion-safe:duration-150 motion-safe:ease-[cubic-bezier(0.23,1,0.32,1)]",
          isOpen && "rotate-90",
        )}
      />
      <span>{children}</span>
    </CollapsibleTrigger>
  );
});

export type ChainOfThoughtContentProps = ComponentProps<typeof CollapsibleContent>;

export const ChainOfThoughtContent = memo(function ChainOfThoughtContent({
  className,
  children,
  ...props
}: ChainOfThoughtContentProps) {
  return (
    <CollapsibleContent
      data-slot="chain-of-thought-content"
      className={cn("outline-none", className)}
      {...props}
    >
      {children}
    </CollapsibleContent>
  );
});

const stepToneClass: Record<ChainOfThoughtStepStatus, string> = {
  running: "text-foreground",
  complete: "text-muted-foreground",
  recovered: "text-muted-foreground",
  failed: "text-muted-foreground",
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
        "flex items-center justify-between gap-2",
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
      {children ?? meta}
    </Tag>
  );
});
