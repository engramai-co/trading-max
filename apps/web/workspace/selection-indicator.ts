export type IndicatorBox = Pick<DOMRectReadOnly, "left" | "top" | "width" | "height">;

export type IndicatorTarget = { x: number; y: number; width: number; height: number };

export function sameIndicatorTarget(
  previous: IndicatorTarget | null,
  next: IndicatorTarget,
  tolerance = 0.5,
) {
  return (
    previous !== null &&
    Math.abs(previous.x - next.x) < tolerance &&
    Math.abs(previous.y - next.y) < tolerance &&
    Math.abs(previous.width - next.width) < tolerance &&
    Math.abs(previous.height - next.height) < tolerance
  );
}

export function indicatorStart(from: IndicatorBox, to: IndicatorBox, target: { x: number; y: number }) {
  const dx = from.left - to.left;
  const dy = from.top - to.top;
  if (!to.width || !to.height) return null;
  if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5 && Math.abs(from.width - to.width) < 0.5) return null;
  return "translate(" + (target.x + dx) + "px, " + (target.y + dy) + "px) scale("
    + from.width / to.width + ", " + from.height / to.height + ")";
}
