import { act, Children, createElement, Fragment, isValidElement, type ComponentProps } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { chartColours } from "@/tests/fixtures/theme-colours";
import type { ResearchLensSnapshot } from "@/lib/types";
import * as foundation from "./foundation";
import { MultiPicker } from "./picker";
import { DeferredPlot } from "./research-reading";
import { Seasonality } from "./research-seasonality";

vi.mock("@/components/locale-provider", () => ({ useLocale: () => ({ locale: "en" }) }));
vi.mock(import("@/ui/charts/palette"), async original => ({ ...await original(), useChartColours: () => chartColours }));
vi.mock("./route-state", () => ({ useRouteState: () => ({ params: new URLSearchParams() }) }));
vi.mock("@tanstack/react-query", async original => ({ ...await original<typeof import("@tanstack/react-query")>(), useQuery: () => ({}) }));

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("keeps cobalt on the latest selected year after removing and reselecting it", () => {
  const years = ["2026", "2025", "2024"];
  const data = { technical: {
    seasonality: [{ month: 1 }],
    yearPaths: Object.fromEntries(years.map(year => [year, [{ day: "01-02", return: 0.1 }]])),
  } } as unknown as ResearchLensSnapshot;
  const panel = vi.spyOn(foundation, "Panel").mockReturnValue(createElement(Fragment));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("window", { HTMLIFrameElement: class {} });
  const root = createRoot({
    nodeType: 1, tagName: "DIV", addEventListener: vi.fn(), ownerDocument: { addEventListener: vi.fn() },
  } as unknown as Element);
  function current() {
    const { action, children } = panel.mock.calls.at(-1)![0];
    if (!isValidElement<ComponentProps<"div">>(action)) throw new Error("Missing year controls");
    const picker = Children.toArray(action.props.children).find(el => isValidElement(el) && el.type === MultiPicker);
    const plot = Children.toArray(children).find(el => isValidElement(el) && el.type === DeferredPlot);
    if (!isValidElement<ComponentProps<typeof MultiPicker>>(picker) || !isValidElement<ComponentProps<typeof DeferredPlot>>(plot))
      throw new Error("Missing year picker or plot");
    return { ...picker.props, series: plot.props.option(chartColours).series };
  }
  try {
    act(() => root.render(createElement(Seasonality, { data, printing: false })));
    const initial = current();
    expect(initial.value).toEqual(years);
    act(() => initial.onChange(initial.value.filter(year => year !== "2026")));
    const removed = current();
    expect(removed.series).toMatchObject([{ name: "2025", color: chartColours.brand }, { name: "2024" }]);
    act(() => removed.onChange([...removed.value, "2026"]));
    const reselected = current();
    expect(reselected.value).toEqual(["2025", "2024", "2026"]);
    expect(reselected.series).toMatchObject([
      { name: "2026", color: chartColours.brand },
      { name: "2025", color: chartColours.text },
      { name: "2024", color: chartColours.axis },
    ]);
  } finally {
    act(() => root.unmount());
  }
});
