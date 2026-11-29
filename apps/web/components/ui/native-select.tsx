import type * as React from "react";
import { ChevronDown } from "lucide-react";
import { cn } from "@/lib/utils";
import { fieldControlVariants } from "./field-control-styles";
import { pickerChevronClass } from "./picker-styles";

type NativeSelectProps = Omit<React.ComponentProps<"select">, "size">;

function NativeSelect({ className, ...props }: NativeSelectProps) {
  return (
    <div className={cn("tm-native-select relative min-w-0", className)} data-slot="native-select-wrapper">
      <select data-slot="native-select" className={cn(fieldControlVariants(), "block [inline-size:100%] min-w-0 appearance-none pe-9 text-ellipsis pointer-coarse:text-[length:max(16px,1rem)]")} {...props} />
      <ChevronDown size={16} aria-hidden="true" className={cn(pickerChevronClass, "absolute end-[12px] [inset-block-start:50%] [translate:0_-50%]")} />
    </div>
  );
}

const NativeSelectOption = "option";

export { NativeSelect, NativeSelectOption };
