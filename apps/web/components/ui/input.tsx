import * as React from "react"
import { Input as InputPrimitive } from "@base-ui/react/input"
import { cn } from "@/lib/utils"
import { fieldControlVariants } from "./field-control-styles"

// Keep the native date segments and their selection highlight aligned as before.
const nativeDateFieldClass = [
  "[&::-webkit-datetime-edit]:[display:revert] [&::-webkit-datetime-edit]:[padding-block:revert]",
  "[&::-webkit-datetime-edit-fields-wrapper]:[padding:revert]",
  "[&::-webkit-datetime-edit-year-field]:[padding-block:revert]",
  "[&::-webkit-datetime-edit-month-field]:[padding-block:revert]",
  "[&::-webkit-datetime-edit-day-field]:[padding-block:revert]",
  "[&::-webkit-date-and-time-value]:[min-height:revert] [&::-webkit-date-and-time-value]:[text-align:revert]",
  "[&::-webkit-calendar-picker-indicator]:[line-height:revert]",
].join(" ")

function Input({ className, type, ...props }: React.ComponentProps<"input">) {
  return (
    <InputPrimitive
      type={type}
      data-slot="input"
      className={cn(
        fieldControlVariants({ kind: "input" }), "w-full min-w-0",
        type === "date" && nativeDateFieldClass,
        className
      )}
      {...props}
    />
  )
}

export const identifierHints = { autoCapitalize: "none", autoCorrect: "off", spellCheck: false } as const

export { Input }
