"use client"

import type { ComponentProps, ReactNode } from "react"
import { SearchIcon } from "lucide-react"
import { InputGroup, InputGroupAddon, InputGroupInput } from "@/components/ui/input-group"

function CommandInput(props: ComponentProps<typeof InputGroupInput>) {
  return (
    <InputGroup>
      <InputGroupAddon aria-hidden="true"><SearchIcon size={20} /></InputGroupAddon>
      <InputGroupInput role="combobox" aria-autocomplete="list" type="text" {...props} />
    </InputGroup>
  )
}

function CommandList({ children, ...props }: ComponentProps<"div">) {
  return (
    // The combobox owns keyboard focus, including in scrollable popup layouts.
    <div data-slot="command-list" role="listbox" tabIndex={-1} {...props}>
      <div className="grid gap-[3px]" role="presentation">{children}</div>
    </div>
  )
}

function CommandGroup({ heading, headingId, children }: { heading: string; headingId: string; children: ReactNode }) {
  return (
    <div data-slot="command-group" role="presentation"
      className="[&:first-child>div:first-child]:pt-0">
      <div id={headingId} aria-hidden="true" className="[padding:12px_12px_8px] text-muted-foreground text-[0.75rem] font-[550]">
        {heading}
      </div>
      <div role="group" aria-labelledby={headingId} className="grid gap-[3px]">{children}</div>
    </div>
  )
}

function CommandOption({ selected, ...props }: ComponentProps<"div"> & { selected: boolean }) {
  return <div data-slot="command-item" role="option" aria-selected={selected} data-selected={selected} {...props} />
}

export { CommandGroup, CommandInput, CommandList, CommandOption }
