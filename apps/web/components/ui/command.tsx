"use client"

import type { ComponentProps } from "react"
import {
  CommandGroup as CommandGroupPrimitive,
  CommandInput as CommandInputPrimitive,
  CommandItem as CommandItemPrimitive,
  CommandList as CommandListPrimitive,
  CommandRoot as CommandPrimitive,
} from "cmdk"
import { SearchIcon } from "lucide-react"
import { InputGroup, InputGroupAddon, InputGroupInput } from "@/components/ui/input-group"

function Command(props: ComponentProps<typeof CommandPrimitive>) {
  return <CommandPrimitive data-slot="command" {...props} />
}

function CommandInput(props: ComponentProps<typeof InputGroupInput>) {
  // The caller owns both filtering and the active result. Keep cmdk's internal
  // query empty so its search effect cannot select the first row again.
  return (
    <InputGroup>
      <InputGroupAddon aria-hidden="true"><SearchIcon size={20} /></InputGroupAddon>
      <CommandInputPrimitive asChild value="">
        <InputGroupInput {...props} />
      </CommandInputPrimitive>
    </InputGroup>
  )
}

// cmdk calls the List slot component to insert its measuring wrapper.
function ListContainer(props: ComponentProps<"div">) {
  return <div {...props} />
}

function CommandList({ children, ...props }: Omit<ComponentProps<typeof CommandListPrimitive>, "asChild">) {
  return (
    <CommandListPrimitive data-slot="command-list" asChild {...props}>
      {/* The input retains focus and supplies the active descendant. */}
      <ListContainer aria-activedescendant={undefined}>{children}</ListContainer>
    </CommandListPrimitive>
  )
}

function CommandGroup(props: ComponentProps<typeof CommandGroupPrimitive>) {
  return <CommandGroupPrimitive data-slot="command-group" {...props} />
}

function CommandItem(props: ComponentProps<typeof CommandItemPrimitive>) {
  return <CommandItemPrimitive data-slot="command-item" {...props} />
}

export { Command, CommandGroup, CommandInput, CommandItem, CommandList }
