"use client";

import { Combobox as ComboboxPrimitive } from "@base-ui/react/combobox";
import { Check, ChevronDown, X } from "lucide-react";
import { floatingPositionClass, floatingSurfaceClass } from "./overlay-styles";
import { cn } from "@/lib/utils";
import {
  pickerActionClass, pickerCheckClass, pickerChevronClass, pickerChipClass, pickerGroupLabelClass,
  pickerItemClass, pickerItemTextClass, pickerListClass, pickerPopupClass, pickerRemoveClass,
} from "./picker-styles";

const Combobox = ComboboxPrimitive.Root;
const ComboboxCollection = ComboboxPrimitive.Collection;
const ComboboxGroup = ComboboxPrimitive.Group;
const ComboboxChips = ComboboxPrimitive.Chips;
const ComboboxInputGroup = ComboboxPrimitive.InputGroup;

function ComboboxTrigger(props: ComboboxPrimitive.Trigger.Props) {
  return (
    <ComboboxPrimitive.Trigger data-slot="combobox-trigger" className={cn("tm-picker-action", pickerActionClass, "disabled:cursor-default")} {...props}>
      <ChevronDown size={16} aria-hidden="true" className={pickerChevronClass} />
    </ComboboxPrimitive.Trigger>
  );
}

function ComboboxClear(props: ComboboxPrimitive.Clear.Props) {
  return (
    <ComboboxPrimitive.Clear data-slot="combobox-clear" className={cn("tm-picker-action", pickerActionClass, "disabled:cursor-default",
      "pointer-coarse:[inline-size:44px] pointer-coarse:[min-block-size:44px] pointer-coarse:-my-px")} {...props}>
      <X size={16} aria-hidden="true" />
    </ComboboxPrimitive.Clear>
  );
}

function ComboboxInput(props: ComboboxPrimitive.Input.Props) {
  return <ComboboxPrimitive.Input data-slot="combobox-input" className={cn(
    "tm-combobox-input flex-1 min-w-0 [min-block-size:1.75rem] p-0 border-0 bg-transparent text-inherit [font:inherit] text-ellipsis outline-none",
    "placeholder:text-placeholder placeholder:opacity-100 pointer-coarse:[font-size:max(16px,1rem)]",
    "[.tm-combobox-field:not(.tm-picker-chips)>_&]:[min-block-size:calc(2.5rem-2px)]",
    "pointer-coarse:[.tm-combobox-field:not(.tm-picker-chips)>_&]:[min-block-size:calc(2.75rem-2px)]",
  )} {...props} />;
}

function ComboboxContent({ anchor, children, container }: {
  anchor: ComboboxPrimitive.Positioner.Props["anchor"];
  children: React.ReactNode;
  container?: ComboboxPrimitive.Portal.Props["container"];
}) {
  return (
    <ComboboxPrimitive.Portal container={container}>
      <ComboboxPrimitive.Positioner anchor={anchor} align="start" sideOffset={8} className={floatingPositionClass}>
        <ComboboxPrimitive.Popup data-slot="combobox-content" className={cn(floatingSurfaceClass, pickerPopupClass, "data-empty:not-has-[.tm-picker-empty]:hidden")}>
          {children}
        </ComboboxPrimitive.Popup>
      </ComboboxPrimitive.Positioner>
    </ComboboxPrimitive.Portal>
  );
}

function ComboboxList(props: ComboboxPrimitive.List.Props) {
  return <ComboboxPrimitive.List data-slot="combobox-list" className={pickerListClass} {...props} />;
}

function ComboboxItem({ children, ...props }: ComboboxPrimitive.Item.Props) {
  return (
    <ComboboxPrimitive.Item data-slot="combobox-item" className={pickerItemClass} {...props}>
      <span className={pickerItemTextClass}>{children}</span>
      <ComboboxPrimitive.ItemIndicator className={pickerCheckClass}>
        <Check size={16} aria-hidden="true" />
      </ComboboxPrimitive.ItemIndicator>
    </ComboboxPrimitive.Item>
  );
}

function ComboboxLabel(props: ComboboxPrimitive.GroupLabel.Props) {
  return <ComboboxPrimitive.GroupLabel className={pickerGroupLabelClass} {...props} />;
}

function ComboboxEmpty(props: ComboboxPrimitive.Empty.Props) {
  return <ComboboxPrimitive.Empty className={"tm-picker-empty [&:not(:empty)]:px-3 [&:not(:empty)]:py-2 [&:not(:empty)]:text-xs/[inherit] [&:not(:empty)]:text-muted-foreground"} {...props} />;
}

function ComboboxChip({ className, children, removeLabel, ...props }: ComboboxPrimitive.Chip.Props & {
  removeLabel?: string;
}) {
  return (
    <ComboboxPrimitive.Chip data-slot="picker-chip" className={cn(pickerChipClass, className)} {...props}>
      {children}
      {removeLabel && (
        <ComboboxPrimitive.ChipRemove aria-label={removeLabel} className={cn(pickerActionClass, pickerRemoveClass)}>
          <X size={16} aria-hidden="true" />
        </ComboboxPrimitive.ChipRemove>
      )}
    </ComboboxPrimitive.Chip>
  );
}

export {
  Combobox, ComboboxChip, ComboboxChips, ComboboxClear, ComboboxCollection, ComboboxContent,
  ComboboxEmpty, ComboboxGroup, ComboboxInput, ComboboxInputGroup, ComboboxItem, ComboboxLabel, ComboboxList, ComboboxTrigger,
};
