"use client";

import { Select as SelectPrimitive } from "@base-ui/react/select";
import { Check, ChevronDown } from "lucide-react";
import { floatingPositionClass, floatingSurfaceClass } from "./overlay-styles";
import { cn } from "@/lib/utils";
import { fieldControlVariants } from "./field-control-styles";
import { pickerCheckClass, pickerChevronClass, pickerGroupLabelClass, pickerItemClass, pickerItemTextClass, pickerListClass, pickerPopupClass } from "./picker-styles";

const Select = SelectPrimitive.Root;
const SelectGroup = SelectPrimitive.Group;
const SelectValue = SelectPrimitive.Value;

function SelectTrigger({ className, children, ...props }: SelectPrimitive.Trigger.Props) {
  return (
    <SelectPrimitive.Trigger data-slot="select-trigger"
      className={cn(
        fieldControlVariants(),
        "tm-select-trigger grid grid-cols-[minmax(0,1fr)_auto] items-center gap-2 [inline-size:100%] text-start cursor-pointer",
        "data-placeholder:text-placeholder data-placeholder:opacity-100",
        className,
      )} {...props}>
      {children}
      <ChevronDown size={16} aria-hidden="true" className={cn(pickerChevronClass, "[grid-area:1/2] [[data-clearable]_&]:invisible pointer-coarse:[[data-clearable]_&]:visible")} />
    </SelectPrimitive.Trigger>
  );
}

function SelectContent({ anchor, children, container, intrinsic, "aria-label": label }: {
  anchor?: SelectPrimitive.Positioner.Props["anchor"];
  children: React.ReactNode;
  container?: SelectPrimitive.Portal.Props["container"];
  "aria-label"?: string;
  intrinsic?: boolean;
}) {
  return (
    <SelectPrimitive.Portal container={container}>
      <SelectPrimitive.Positioner anchor={anchor} className={floatingPositionClass} align="start" sideOffset={8} alignItemWithTrigger={false}>
        <SelectPrimitive.Popup data-slot="select-content" data-intrinsic={intrinsic || undefined}
          className={cn(floatingSurfaceClass, pickerPopupClass)} onKeyDown={(event) => {
            if (event.nativeEvent.isComposing || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
            const options = event.currentTarget.querySelectorAll<HTMLElement>('[role="option"]:not([aria-disabled="true"])');
            if (options.length < 2) return;
            const first = options[0];
            const last = options[options.length - 1];
            const up = event.key === "ArrowUp";
            if ((up ? first : last) !== event.target) return;
            // Preserve the previous wrap at the ends; Base UI handles navigation inside the list.
            event.preventDefault();
            event.preventBaseUIHandler();
            const list = event.currentTarget.querySelector<HTMLElement>('[role="listbox"]');
            if (list) list.scrollTop = up ? list.scrollHeight : 0;
            (up ? last : first).focus({ preventScroll: true });
          }}>
          <SelectPrimitive.List className={pickerListClass} aria-label={label}>{children}</SelectPrimitive.List>
        </SelectPrimitive.Popup>
      </SelectPrimitive.Positioner>
    </SelectPrimitive.Portal>
  );
}

function SelectLabel(props: SelectPrimitive.GroupLabel.Props) {
  return <SelectPrimitive.GroupLabel className={pickerGroupLabelClass} {...props} />;
}

function SelectItem({ children, ...props }: SelectPrimitive.Item.Props) {
  return (
    <SelectPrimitive.Item data-slot="select-item" className={pickerItemClass} {...props}>
      <SelectPrimitive.ItemText className={pickerItemTextClass}>{children}</SelectPrimitive.ItemText>
      <SelectPrimitive.ItemIndicator className={pickerCheckClass}>
        <Check size={16} aria-hidden="true" />
      </SelectPrimitive.ItemIndicator>
    </SelectPrimitive.Item>
  );
}

export { Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue };
