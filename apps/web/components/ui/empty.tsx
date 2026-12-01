import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

const emptyClass = [
  "mx-empty flex min-h-[200px] min-w-0 flex-col items-center justify-center px-[15px] py-[28px] text-center",
  "[:where(&>h2,&>h3)]:text-[0.875rem] [:where(&>h2,&>h3)]:font-semibold [:where(&>h2,&>h3)]:leading-[1.8] [:where(&>h2,&>h3)]:text-balance",
  "[&_p]:wrap-anywhere [&_p]:text-[0.75rem] [&_p]:leading-[1.8] [&_p]:max-w-[400px] [&_p]:text-(color:--mx-muted) [&_p]:mt-[8px] [&_p]:mb-[17px]",
  // Keep ordinary Chinese wrapping at the narrowest widths.
  "min-[360px]:[&_p:lang(zh)]:text-pretty",
  "[.mx-not-found_&_p:lang(zh)]:text-balance",
].join(" ");

function Empty({ className, ...props }: ComponentProps<"div">) {
  return <div data-slot="empty" className={cn(
    emptyClass,
    className,
  )} {...props} />;
}

function EmptyTitle({ as: Heading = "h3", ...props }: ComponentProps<"h3"> & { as?: "h2" | "h3" }) {
  return <Heading data-slot="empty-title" {...props} />;
}

function EmptyDescription(props: ComponentProps<"p">) {
  return <p data-slot="empty-description" {...props} />;
}

export { Empty, EmptyTitle, EmptyDescription };
