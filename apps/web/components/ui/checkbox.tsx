"use client";

import { Checkbox as CheckboxPrimitive } from "@base-ui/react/checkbox";
import { CheckboxGroup } from "@base-ui/react/checkbox-group";
import { Check, Minus } from "lucide-react";
import { useId, type ReactNode } from "react";
import { cn } from "@/lib/utils";
import { choiceButtonClass, choiceLabelClass } from "./choice-styles";

function Checkbox({
  className,
  description,
  label,
  indeterminate,
  id,
  ...props
}: CheckboxPrimitive.Root.Props & { label: ReactNode; description?: ReactNode }) {
  const generatedId = useId();
  const controlId = id ?? generatedId;
  const labelId = controlId + "-label";
  const descriptionId = description ? controlId + "-description" : undefined;
  return (
    <label className={cn(choiceLabelClass, className)} htmlFor={controlId} data-disabled={props.disabled || undefined}>
      <CheckboxPrimitive.Root
        {...props}
        id={controlId}
        nativeButton
        render={<button type="button" />}
        aria-labelledby={labelId}
        aria-describedby={descriptionId}
        indeterminate={indeterminate}
        data-slot="checkbox"
        className={cn(choiceButtonClass, "size-[18px] place-items-center bg-field border border-input rounded-(--radius-checkbox) text-primary-foreground",
          "[transition:background-color_var(--motion-fast),border-color_var(--motion-fast)]",
          "[&:is([data-checked],[data-indeterminate])]:bg-primary [&:is([data-checked],[data-indeterminate])]:border-primary",
          "[@media(hover:hover)]:[.tm-choice-label:not([data-disabled]):hover_&[data-unchecked]]:border-[var(--input-hover)]",
        )}
      >
        <CheckboxPrimitive.Indicator data-slot="checkbox-indicator" className="grid forced-colors:text-[ButtonText]">
          {indeterminate ? <Minus size={14} /> : <Check size={14} />}
        </CheckboxPrimitive.Indicator>
      </CheckboxPrimitive.Root>
      <span>
        <span id={labelId}>{label}</span>
        {description && <small id={descriptionId} className="tm-choice-description block text-xs/[inherit] text-muted-foreground">{description}</small>}
      </span>
    </label>
  );
}

export { Checkbox, CheckboxGroup };
