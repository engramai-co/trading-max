"use client"

import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "@/lib/utils"

import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { fieldControlVariants } from "./field-control-styles"

function InputGroup({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="input-group"
      role="group"
      className={cn(
        fieldControlVariants(),
        "relative flex w-full min-w-0 items-center px-0",
        "has-[>[data-slot=input-group-control]:focus-visible]:[outline:2px_solid_var(--ring)] has-[>[data-slot=input-group-control]:focus-visible]:outline-offset-2",
        "forced-colors:has-[>[data-slot=input-group-control]:focus-visible]:outline-[Highlight]",
        "has-[>[data-align=inline-start]]:[&>[data-slot=input-group-control]]:ps-2",
        className
      )}
      {...props}
    />
  )
}

const inputGroupAddonVariants = cva(
  "flex shrink-0 items-center justify-center text-muted-foreground",
  {
    variants: {
      align: {
        "inline-start": "order-first pl-3",
        "inline-end": "order-last",
      },
    },
    defaultVariants: {
      align: "inline-start",
    },
  }
)

function InputGroupAddon({
  className,
  align = "inline-start",
  ...props
}: React.ComponentProps<"div"> & VariantProps<typeof inputGroupAddonVariants>) {
  return (
    <div
      role="group"
      data-slot="input-group-addon"
      data-align={align}
      className={cn(inputGroupAddonVariants({ align }), className)}
      onClick={(e) => {
        if ((e.target as HTMLElement).closest("button")) {
          return
        }
        e.currentTarget.parentElement?.querySelector("input")?.focus()
      }}
      {...props}
    />
  )
}

function InputGroupInput({
  className,
  ...props
}: React.ComponentProps<"input">) {
  return (
    <Input
      data-slot="input-group-control"
      className={cn(
        "flex-1 -my-px border-0 bg-transparent disabled:opacity-100 data-disabled:opacity-100 focus-visible:outline-none",
        className
      )}
      {...props}
    />
  )
}

function InputGroupTextarea({
  className,
  ...props
}: React.ComponentProps<typeof Textarea>) {
  return (
    <Textarea
      data-slot="input-group-control"
      className={cn(
        "flex-1 resize-none [min-block-size:calc(2.5rem-2px)] pointer-coarse:[min-block-size:calc(2.5rem-2px)] border-0 bg-transparent disabled:opacity-100 data-disabled:opacity-100 focus-visible:outline-none",
        className
      )}
      {...props}
    />
  )
}

export {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
  InputGroupTextarea,
}
