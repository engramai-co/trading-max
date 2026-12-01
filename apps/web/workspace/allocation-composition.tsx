"use client";

import { formHelpClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import { useReducedMotion } from "@/lib/hooks";
import { useId, useMemo, useRef, useState, type ReactNode } from "react";
import type { ECharts, EChartsOption } from "echarts";
import { CenteredCopy } from "@/ui/centered-copy";
import { useAllocationChartColours, useChartColours } from "@/ui/charts/palette";
import { useECharts } from "@/ui/charts/use-echarts";
import { currency, percent } from "@/workspace/data";
import { Empty, useCopy } from "./foundation";

export type AllocationSlice = {
  name: string;
  value: number | null;
  weight: number | null;
  fullName?: string;
  category?: string;
  entityId?: string;
  group?: "tail" | "unresolved";
  directValue?: number;
  indirectValue?: number;
};

export const ALLOCATION_SLICE_OPACITY = 1;

export function AllocationComposition({ rows, companies = false, remainder, initialGroup, onInspect, reading }: {
  rows: AllocationSlice[];
  companies?: boolean;
  initialGroup?: AllocationSlice["group"];
  onInspect?: (row: AllocationSlice) => void;
  reading?: ReactNode;
  remainder?: { value: number; weight: number };
}) {
  const t = useCopy();
  const colours = useChartColours();
  const palette = useAllocationChartColours();
  const reduced = useReducedMotion();
  const description = useId();
  const detailId = useId();
  // The slice or row under the pointer or keyboard focus; the centre shows it until the pointer leaves.
  const [preview, setPreview] = useState<number | null>(null);
  const chart = useRef<ECharts | null>(null);
  const bound = useRef<WeakSet<ECharts>>(new WeakSet());
  const slices = useMemo(() => {
    const visible = rows.slice(0, 12);
    const rest = rows.slice(12);
    const grouped = rest.length ? [...visible, {
      name: companies ? t("其余公司", "Other companies") : t("其余分类", "Other categories"),
      category: "tail", group: "tail" as const,
      value: rest.every((row) => row.value !== null)
        ? rest.reduce((sum, row) => sum + row.value!, 0) : null,
      weight: rest.every((row) => row.weight !== null)
        ? rest.reduce((sum, row) => sum + row.weight!, 0) : null,
      ...(companies ? {
        directValue: rest.reduce((sum, row) => sum + (row.directValue ?? 0), 0),
        indirectValue: rest.reduce((sum, row) => sum + (row.indirectValue ?? 0), 0),
      } : {}),
    }] : visible;
    return remainder ? [...grouped, {
      name: t("未穿透与其他资产", "Unresolved & other assets"),
      category: "unresolved", group: "unresolved" as const,
      ...remainder,
    }] : grouped;
  }, [rows, t, companies, remainder]);
  const [selected, setSelected] = useState(() => initialGroup ? Math.max(0,slices.findIndex(s => s.group === initialGroup)) : 0);
  const colour = (index: number) => remainder && index === slices.length - 1
    ? colours.axis : palette[index];
  const activeIndex = Math.min(selected, Math.max(0, slices.length - 1));
  const active = slices[activeIndex];
  function select(index: number) {
    setSelected(index);
    onInspect?.(slices[index]);
  }
  const shown = slices[preview ?? activeIndex] ?? active;
  const option = useMemo<EChartsOption>(() => ({
    backgroundColor: "transparent",
    animation: !reduced,
    animationDuration: 250,
    animationDurationUpdate: 0,
    // The centre answers for the slice under the pointer, so the ring has no tooltip.
    tooltip: { show: false },
    series: [{
      type: "pie", radius: ["58%", "80%"], center: ["50%", "50%"],
      label: { show: false }, labelLine: { show: false },
      stillShowZeroSum: false,
      padAngle: 0.8,
      emphasis: { scale: false, itemStyle: { borderColor: colours.text, borderWidth: 2 } },
      data: slices.map((row, index) => ({
        name: row.name, value: Math.max(0, row.weight ?? 0),
        itemStyle: {
          color: remainder && index === slices.length - 1 ? colours.axis : palette[index],
          opacity: ALLOCATION_SLICE_OPACITY,
          borderColor: index === activeIndex ? colours.text : colours.axis,
          borderWidth: index === activeIndex ? 2 : index === 12 ? 1 : 0,
          borderRadius: 2,
        },
      })),
    }],
  }), [activeIndex, colours, palette, reduced, slices, remainder]);
  const { ref: canvas } = useECharts(option, "core", chart, undefined, (event) => {
    if (event.componentType === "series" && event.seriesType === "pie")
      select(event.dataIndex);
  });
  // Bound on first approach, so a chart rebuilt after a resize or theme change is bound too.
  const bind = () => {
    const instance = chart.current;
    if (!instance || bound.current.has(instance)) return;
    bound.current.add(instance);
    instance.on("mouseover", (event) => {
      if (event.componentType === "series" && event.seriesType === "pie") setPreview(event.dataIndex);
    });
    instance.on("mouseout", () => setPreview(null));
    instance.on("globalout", () => setPreview(null));
  };
  // A row under the pointer or keyboard focus lights its slice and softens the rest.
  const highlight = (index: number | null) => {
    setPreview(index);
    chart.current?.dispatchAction({ type: "downplay", seriesIndex: 0 });
    if (index != null) chart.current?.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: index });
  };

  if (!active || !slices.some((row) => (row.weight ?? 0) > 0))
    return <Empty title={t("暂无配置数据", "No allocation data")} />;

  return (
    <div className="mx-allocation-composition mt-6 mb-8 grid grid-cols-[minmax(260px,.9fr)_minmax(280px,1.1fr)] items-start gap-8 [@media(max-width:1050px)]:grid-cols-1 [@media(max-width:1050px)]:gap-4">
      <div className="mx-allocation-visual relative min-w-0">
        <div
          ref={canvas}
          className="mx-allocation-canvas h-[320px] w-full"
          role="group"
          aria-label={t("配置组成", "Allocation composition")}
          aria-roledescription={t("交互环形图", "Interactive doughnut chart")}
          aria-describedby={description}
          aria-controls={detailId}
          tabIndex={0}
          onPointerEnter={bind}
          onKeyDown={(event) => {
            if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
            event.preventDefault();
            select(event.key === "Home" ? 0 : event.key === "End" ? slices.length - 1
              : (activeIndex + (event.key === "ArrowRight" ? 1 : -1) + slices.length) % slices.length);
          }}
        />
        <div className="mx-allocation-center pointer-events-none absolute top-[160px] left-1/2 grid w-[145px] gap-1.5 text-center [transform:translate(-50%,-50%)]" aria-hidden="true">
          <span className="truncate text-[13px]">{shown.name}</span>
          <strong className="text-[30px] leading-[1.2] tabular-nums">{percent(shown.weight)}</strong>
          <small className="text-muted-foreground">{currency(shown.value, "GBP", 0)}</small>
        </div>
        {companies ? <span id={description} className="sr-only">
          {t("点击扇区或公司查看详情，也可用左右方向键切换。", "Select a slice or company for details. Arrow keys also switch companies.")}
        </span> : <p id={description} className={formHelpClass + " mx-3 my-0 text-center leading-[1.7] phone-viewport:leading-[1.5]"}>
          <CenteredCopy>{t("点击扇区或分类查看详情，也可用左右方向键切换。", "Select a slice or category for details. Arrow keys also switch categories.")}</CenteredCopy>
        </p>}
      </div>
      <div className="mx-allocation-details min-w-0 pt-4 [@media(max-width:1050px)]:pt-0 [&_h3]:my-0 [&_h3]:mt-mx-xs [&_h3]:mb-px-20 [&_h3]:wrap-anywhere [&_h3]:text-[20px] [&_p]:m-0">
        <section id={detailId} aria-label={t("所选分类详情", "Selected category details")} aria-live="polite" aria-atomic="true">
          <p className={formHelpClass}>{t("所选分类", "Selected category")}</p>
          <h3>{active.fullName || active.name}</h3>
          <dl className="mx-allocation-facts mx-0 mt-0 mb-6 flex flex-wrap gap-x-9 gap-y-[18px] [&_dt]:mb-2 [&_dt]:text-[12px] [&_dt]:text-muted-foreground [&_dd]:m-0 [&_dd]:text-[24px] [&_dd]:leading-[1.3] [&_dd]:font-semibold [&_dd]:tabular-nums">
            <div><dt>{t("金额 · GBP", "Value · GBP")}</dt><dd>{currency(active.value, "GBP", 2)}</dd></div>
            <div><dt>{t("配置占比", "Allocation weight")}</dt><dd>{percent(active.weight)}</dd></div>
            {companies && active.directValue !== undefined && <div><dt>{t("直接持有", "Direct")}</dt><dd>{currency(active.directValue, "GBP", 2)}</dd></div>}
            {companies && active.indirectValue !== undefined && <div><dt>{t("基金内持有", "Via funds")}</dt><dd>{currency(active.indirectValue, "GBP", 2)}</dd></div>}
          </dl>
          {!companies && activeIndex === 12 && rows.length > 12 && (
            <Disclosure key={activeIndex} open>
              <summary>{t("包含分类", "Included categories")} · {rows.length - 12}</summary>
              <ul className="mx-allocation-other mx-0 mt-3 mb-5 max-h-[180px] list-none overflow-auto p-0 [&_li]:flex [&_li]:justify-between [&_li]:gap-3 [&_li]:border-b [&_li]:border-border [&_li]:py-2 [&_li]:text-[12px] [&_li_span:first-child]:wrap-anywhere [&_li_span:last-child]:shrink-0 [@media(max-width:420px)]:[&_li]:flex-wrap [@media(max-width:420px)]:[&_li]:gap-1">
                {rows.slice(12).map((row, index) => (
                  <li key={index}><span>{row.name}</span><span>{currency(row.value, "GBP", 2)} · {percent(row.weight)}</span></li>
                ))}
              </ul>
            </Disclosure>
          )}
        </section>
        {reading}
        <div role="group" aria-label={t("选择配置分类", "Choose allocation category")} className="mx-allocation-choices grid grid-cols-2 gap-1.5 [@media(max-width:420px)]:grid-cols-1">
          {slices.map((row, index) => (
            <button className="flex min-h-[44px] w-full cursor-pointer items-center gap-2 rounded-[7px] border border-transparent bg-transparent p-2.5 text-left text-foreground [&[aria-pressed=false]:hover]:bg-muted aria-pressed:border-link aria-pressed:bg-selection" key={index} type="button" aria-pressed={index === activeIndex}
              aria-controls={detailId} onClick={() => select(index)}
              onPointerEnter={() => highlight(index)} onPointerLeave={() => highlight(null)}
              onFocus={() => highlight(index)} onBlur={() => highlight(null)}>
              <i className="size-[9px] shrink-0 rounded-[50%]" aria-hidden="true" style={{ backgroundColor: colour(index) }} />
              <span className="min-w-0 text-[12px] wrap-anywhere">{row.name}</span><strong className="ml-auto text-[12px] font-[550] whitespace-nowrap tabular-nums phone-viewport:font-semibold">{percent(row.weight)}</strong>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
