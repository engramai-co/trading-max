declare module "next/dist/compiled/web-vitals" {
  type Observe = (report: (metric: { value: number }) => void) => void;
  export const onINP: Observe;
  export const onLCP: Observe;
  export const onCLS: Observe;
}
