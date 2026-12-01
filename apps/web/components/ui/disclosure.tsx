import type { ComponentProps } from "react";

const disclosureClass = [
  "[:where(&>summary)]:list-none [&>summary::-webkit-details-marker]:hidden",
  "[:where(&>summary)]:flex [:where(&>summary)]:items-center [:where(&>summary)]:gap-[8px] [:where(&>summary)]:w-fit [:where(&>summary)]:max-w-full",
  "[:where(&>summary)]:text-(color:--mx-ink) [:where(&>summary)]:font-medium [:where(&>summary)]:[transition:color_150ms_var(--mx-ease)]",
  "[@media(hover:hover)]:[:where(&>summary:hover)]:text-(color:--mx-brand)",
  // Only the chevron moves. The content stays visible if a WebView pauses the animation.
  "[:where(&>summary)]:before:size-[6px] [:where(&>summary)]:before:flex-none [:where(&>summary)]:before:content-['']",
  "[:where(&>summary)]:before:[margin:0_3px_2px_1px] [:where(&>summary)]:before:[border-right:1.5px_solid_var(--mx-muted)] [:where(&>summary)]:before:[border-bottom:1.5px_solid_var(--mx-muted)]",
  "[:where(&:not([open])>summary)]:before:[transform:rotate(-45deg)] [:where(&[open]>summary)]:before:[transform:rotate(45deg)]",
  "[:where(&[open]>summary)]:before:mb-[4px] motion-safe:[:where(&>summary)]:before:[transition:transform_180ms_var(--mx-ease)]",
  "motion-safe:[:where(&[open]>:not(summary))]:animate-[mx-reveal_200ms_var(--mx-ease)_both]",
  "motion-reduce:[:where(&[open]>:not(summary))]:animate-[mx-reveal_0.01ms_var(--mx-ease)_both]",
  "pointer-coarse:[:where(&>summary)]:min-h-[44px] pointer-coarse:[:where(&>summary)]:py-[11px]",
  "[:where(&.mx-disclosure)]:[border:1px_solid_var(--mx-border)] [:where(&.mx-disclosure)]:rounded-[7px] [:where(&.mx-disclosure)]:p-[15px] [:where(&.mx-disclosure)]:text-[12px]",
  "[:where(&.mx-disclosure[open]>summary)]:mb-[15px] phone-viewport:[:where(.mx-page_&.mx-disclosure>summary)]:font-semibold",
].join(" ");

const detailsClass = [
  "mx-details [:where(&)]:text-[12px] [:where(&)]:leading-[1.7]",
  "[:where(&>summary)]:px-0 [@media_not_all_and_(pointer:coarse)]:[:where(&>summary)]:py-px-14",
  "phone-viewport:[:where(.mx-page_&)]:text-(length:--mx-text-body) phone-viewport:[:where(.mx-page_&)]:font-normal phone-viewport:[:where(.mx-page_&)]:leading-[1.5]",
].join(" ");

export const chartDataClass = [
  "mx-chart-data [:where(&)]:mt-px-18 [:where(&)]:[border-top:1px_solid_var(--mx-border)] [:where(&)]:pt-px-12",
  "[:where(&>summary)]:cursor-pointer [:where(&>summary)]:min-h-[36px] [:where(&>summary)]:text-[12px]",
  "phone-viewport:[:where(.mx-page_&>summary)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&>summary)]:font-medium phone-viewport:[:where(.mx-page_&>summary)]:leading-[1.5]",
].join(" ");

const bareDisclosureLinks = "pointer-coarse:[:where(&_a)]:inline-block pointer-coarse:[:where(&_a)]:[padding-block:10px]";

type DisclosureProps = ComponentProps<"details"> & {
  variant?: "details" | "chart-data";
};

export function Disclosure({ className, variant, ...props }: DisclosureProps) {
  const variantClass = variant === "details" ? detailsClass : variant === "chart-data" ? chartDataClass : "";
  const links = !variant && className === undefined ? bareDisclosureLinks : "";
  return <details {...props} className={`${disclosureClass} ${variantClass} ${className ?? links}`.trim()} />;
}
