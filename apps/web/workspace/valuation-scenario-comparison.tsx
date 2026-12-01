"use client";

import { useCallback, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import type { ECharts } from "echarts";
import type { ChartColours } from "@/ui/charts/palette";
import type { Preview } from "./research-facts";
import { DeferredPlot } from "./research-reading";
import { useRetainedResult } from "./retained-result";
import { quoteValue } from "./financial-values";
import { percent, tone } from "@/workspace/data";
import { useCopy } from "./foundation";
import { minus } from "./reading-figures";
import { draftMarkClass } from "./valuation-styles";

const KEYS = ["bear", "base", "bull"] as const;
type ScenarioKey = (typeof KEYS)[number];
type Copy = (zh: string, en: string) => string;
const SCENARIO_NAMES: Record<ScenarioKey, (t: Copy) => string> = {
  bear: (t) => t("保守", "Bear"),
  base: (t) => t("中性", "Base"),
  bull: (t) => t("乐观", "Bull"),
};

export function ValuationScenarioComparison({ preview, selected, onSelect, beforeDraft, stagedScenarios = [], pendingScenarios = [] }: {
  preview: Preview;
  beforeDraft?: Preview;
  stagedScenarios?: string[];
  pendingScenarios?: string[];
  selected: string;
  onSelect: (scenario: string) => void;
}) {
  const t = useCopy();
  const keys = KEYS;
  const plotted = useMemo(() => KEYS.filter(key => !pendingScenarios.includes(key)), [pendingScenarios]);
  const seriesName = useCallback((key: ScenarioKey) =>
    SCENARIO_NAMES[key](t) + (pendingScenarios.includes(key) ? t(" · 待计算", " · Pending")
      : stagedScenarios.includes(key) ? t(" · 草稿", " · Draft") : ""), [pendingScenarios, stagedScenarios, t]);
  const name = (key: ScenarioKey) => SCENARIO_NAMES[key](t);
  // The cards above already carry each value and gap, so the chart has no tooltip:
  // a line under the pointer lights its card, and a card under the pointer or focus lights its line.
  const [hovered, setHovered] = useState<ScenarioKey | null>(null);
  const chart = useRef<ECharts | null>(null);
  const bound = useRef<WeakSet<ECharts>>(new WeakSet());
  const bind = () => {
    const instance = chart.current;
    if (!instance || bound.current.has(instance)) return;
    bound.current.add(instance);
    instance.on("mouseover", (event) => {
      if (event.componentType !== "series") return;
      // A line body reports its index. Hidden pending lines change the active series order.
      const series = event.seriesId ? undefined : instance.getOption().series;
      const id = event.seriesId ?? (Array.isArray(series) ? series[event.seriesIndex ?? -1]?.id : null);
      setHovered(KEYS.find(key => key === id) ?? null);
    });
    instance.on("mouseout", () => setHovered(null));
    instance.on("globalout", () => setHovered(null));
  };
  const light = (key: ScenarioKey | null) => {
    setHovered(key);
    chart.current?.dispatchAction({ type: "downplay" });
    if (key) chart.current?.dispatchAction({ type: "highlight", seriesId: key });
  };
  const visibleExtent = Math.max(0.25, Math.ceil(Math.max(0, ...plotted.map((key) => Math.abs(preview.scenarios[key].upside))) / 0.25) * 0.25);
  // Keep the scale during recalculation unless a newly settled line needs more room.
  const extent = useRetainedResult(visibleExtent, Object.is,
    (next, previous) => pendingScenarios.length === 0 || next >= previous) ?? visibleExtent;
  // Unlevered equity cannot lose more than 100%, so the downside scale never extends below -100%.
  const minBound = -Math.min(1, extent);
  const maxBound = extent;
  // Hovering only lights a card; the option is rebuilt only when its data changes,
  // since a new option resets the chart and would drop the line's highlight.
  const option = useCallback((c: ChartColours) => ({
    animation: false,
    grid: { left: stagedScenarios.length ? 94 : 54, right: 38, top: 32, bottom: 28 },
    xAxis: {
      type: "value" as const, min: minBound, max: maxBound, splitNumber: 4,
      axisLabel: { formatter: (v: number) => minus(percent(v, true, 0)) },
      axisLine: { show: false }, axisTick: { show: false },
      splitLine: { show: false },
    },
    yAxis: {
      type: "category" as const, inverse: true, data: KEYS.map(seriesName),
      axisLine: { show: false }, axisTick: { show: false }, splitLine: { show: false },
    },
    tooltip: { show: false },
    series: plotted.map((key, i) => ({
      id: key, name: seriesName(key), type: "line" as const, symbol: "circle", symbolSize: selected === key ? 10 : 7,
      // The whole line answers the pointer, not only its two dots.
      triggerLineEvent: true,
      data: [[0, KEYS.indexOf(key)], [preview.scenarios[key].upside, KEYS.indexOf(key)]],
      lineStyle: { color: selected === key ? c.brand : c.comparison, width: selected === key ? 2 : 1.5 },
      itemStyle: { color: selected === key ? c.brand : c.comparison },
      emphasis: { lineStyle: { width: 2 } },
      markLine: i === 0 ? {
        silent: true, symbol: "none" as const, data: [{ xAxis: 0 }],
        lineStyle: { color: c.axis, type: [3, 3], width: 1 },
        label: { formatter: t("现价", "Current price"), position: "start" as const, color: c.text },
      } : undefined,
    })),
  }), [maxBound, minBound, plotted, preview, selected, seriesName, stagedScenarios.length, t]);
  return (
    <div className="mx-scenario-comparison" onPointerEnter={bind}>
      <div className="mx-scenario-spot mb-[20px] flex items-baseline gap-[12px] text-[13px]">
        <span className="text-muted-foreground">{t("现价", "Current price")}</span>
        <strong className="text-[22px] tabular-nums">{quoteValue(preview.basis.spot, preview.basis.currency)}</strong>
      </div>
      <div className="mx-scenario-cards grid [--mx-scenario-gap:var(--spacing-mx-sm)] gap-(--mx-scenario-gap) [@media(max-width:480px)]:[--mx-scenario-gap:var(--spacing-mx-xs)]
        grid-cols-[repeat(auto-fit,minmax(min(100%,max(4.25rem,calc((100%-2*var(--mx-scenario-gap))/3))),1fr))]
        [.mx-model-workbench:has(.mx-assumption-picker[data-reviewing])_&]:[&_button]:grid-rows-[auto_auto_auto_3lh]
        [.mx-model-workbench:has(.mx-assumption-picker[data-reviewing])_&]:[&_button]:[align-content:start]" role="group" aria-label={t("选择估值情景", "Select a valuation scenario")}>
        {keys.map((key) => {
          const scenario = preview.scenarios[key];
          const staged = beforeDraft && stagedScenarios.includes(key);
          const displayed = staged ? beforeDraft.scenarios[key] : scenario;
          const floor = " · " + t("按零计", "Zero floor");
          return <Button variant="outline" key={key}
            className="grid min-w-0 justify-stretch gap-[7px] rounded-[var(--radius-panel)] border-border bg-card p-3.5
              text-start text-xs font-normal leading-[inherit] whitespace-normal tabular-nums
              data-[hover]:bg-accent aria-pressed:border-link aria-pressed:bg-selection aria-pressed:data-[hover]:bg-selection
              max-[480px]:px-1.5 max-[480px]:py-2.5
              forced-colors:aria-pressed:[&:not(:focus-visible)]:outline-[Highlight]
              forced-colors:aria-pressed:[&:not(:focus-visible)]:[outline-width:2px]
              forced-colors:aria-pressed:[&:not(:focus-visible)]:-outline-offset-2"
            aria-pressed={selected === key} data-hover={hovered === key || undefined}
            onClick={() => onSelect(key)}
            onPointerEnter={() => light(key)} onPointerLeave={() => light(null)}
            onFocus={() => light(key)} onBlur={() => light(null)}>
            <span className="min-w-0 wrap-anywhere">{name(key)}{displayed.equityFloorAdjustment > 0 && floor}</span>
            <strong className="min-w-0 overflow-x-auto text-[clamp(15px,1.7vw,23px)] whitespace-nowrap">{quoteValue(displayed.value, preview.basis.currency)}</strong>
            <span className={`min-w-0 whitespace-nowrap mx-${tone(displayed.upside)}`}>{percent(displayed.upside, true, 2)}</span>
            {staged && <span className={`mx-draft-reading min-w-0 wrap-anywhere ${draftMarkClass}`}>{t("草稿", "Draft")} {pendingScenarios.includes(key) ? "…" : `${quoteValue(scenario.value, preview.basis.currency)} (${percent(scenario.upside, true, 2)})${scenario.equityFloorAdjustment > 0 ? floor : ""}`}</span>}
          </Button>;
        })}
      </div>
      <DeferredPlot
        research
        updateWhileReading
        label={[t("情景估值与现价的百分比差距", "Scenario valuations relative to current price"), ...keys.filter(key => stagedScenarios.includes(key)).map(seriesName)].join(" · ")}
        height={180}
        controller={chart}
        option={option}
      />
    </div>
  );
}
