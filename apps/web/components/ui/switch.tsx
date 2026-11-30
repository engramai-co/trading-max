"use client";

import { Switch as SwitchPrimitive } from "@base-ui/react/switch";
import { Spinner } from "./spinner";
import { useId, type ReactNode } from "react";
import { cn } from "@/lib/utils";
import { choiceButtonClass, choiceLabelClass } from "./choice-styles";

function Switch({
  className,
  label,
  labelPosition = "right",
  saving,
  id,
  ...props
}: SwitchPrimitive.Root.Props & {
  label?: ReactNode;
  labelPosition?: "left" | "right";
  saving?: boolean;
}) {
  const generatedId = useId();
  const controlId = id ?? generatedId;
  const labelId = label ? controlId + "-label" : undefined;
  const control = (
    <SwitchPrimitive.Root
      {...props}
      id={controlId}
      nativeButton
      render={<button type="button" />}
      aria-busy={saving || props["aria-busy"]}
      aria-labelledby={props["aria-labelledby"] ?? labelId}
      data-slot="switch"
      className={cn(choiceButtonClass, "w-[40px] h-[22px] p-[2px] border border-transparent rounded-(--radius-control) bg-switch-off",
        "[transition:background-color_var(--motion-fast)] data-checked:bg-primary forced-colors:border-[ButtonText]",
        "[@media(hover:hover)]:[.tm-choice-label:not([data-disabled]):hover_&[data-unchecked]]:bg-(--switch-off-hover)",
        "[@media(hover:hover)]:[.tm-choice-label:not([data-disabled]):hover_&[data-checked]]:bg-(--primary-hover)",
        !label && "after:absolute after:[inset-block:calc((20px-var(--tm-choice-target))/2)] after:[inset-inline:calc((38px-var(--tm-choice-target))/2)] after:content-['']",
      )}
    >
      <SwitchPrimitive.Thumb data-slot="switch-thumb" className={cn(
        "grid place-items-center size-mx-md rounded-[50%] bg-primary-foreground text-(--primary-active) pointer-events-none",
        "[transform:translateX(0)] data-checked:[transform:translateX(18px)] motion-safe:[transition:transform_var(--motion-fast)]",
        "forced-colors:bg-[ButtonText] forced-colors:text-[ButtonFace] forced-colors:[forced-color-adjust:none]",
      )}>
        {saving && <Spinner className="motion-reduce:animate-spin" />}
      </SwitchPrimitive.Thumb>
    </SwitchPrimitive.Root>
  );
  return label ? (
    <label className={cn(choiceLabelClass, className)} htmlFor={controlId} data-disabled={props.disabled || undefined}>
      {labelPosition === "left" && <span id={labelId}>{label}</span>}
      {control}
      {labelPosition === "right" && <span id={labelId}>{label}</span>}
    </label>
  ) : (
    <span className={cn(choiceLabelClass, "justify-center", className)} data-disabled={props.disabled || undefined} data-standalone="">
      {control}
    </span>
  );
}

export { Switch };
