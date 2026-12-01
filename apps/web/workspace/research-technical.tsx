"use client";

import { Disclosure } from "@/components/ui/disclosure";
import { researchTechnicalDisclosureClass, rankingLinkClass } from "./research-styles";
import { cn } from "@/lib/utils";

import type { ResearchLensSnapshot, TechnicalScoreSummary } from "@/lib/types";
import { ArrowRight, ChevronDown, ChevronRight, Minus, TrendingDown, TrendingUp } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useId, useLayoutEffect, useState, useSyncExternalStore, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { useLocale } from "@/components/locale-provider";
import { formatDate } from "@/ui/formatters";
import { number, percent } from "./data";
import { Empty, Help, Panel, Pending, QueryError, QueryReadStatus, useCopy } from "./foundation";
import { PriceHistory } from "./research-price";
import { TechnicalView } from "./research-company";
import { researchLensQuery, seasonalityBenchmarkQuery } from "./research-queries";
import { ResearchReading, technicalSections, useApproached } from "./research-reading";
import { Seasonality } from "./research-seasonality";
import { useRouteState } from "./route-state";
import { watchResearchClock } from "./research-clock";
import { factorMeaning, impactTone, stateName, technicalGroups, technicalScoreDay } from "./technical-diagnosis";

export function TechnicalScoreCard({ data, quote, compact = false, pending = false }: {
  data?: TechnicalScoreSummary | null; quote?: NonNullable<ResearchLensSnapshot["context"]>["quote"]; compact?: boolean; pending?: boolean;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const { update } = useRouteState("push");
  const asOf = data?.asOf;
  const getScoreDate = useCallback(() => {
    if (!asOf) return "";
    const { today, session } = technicalScoreDay(quote, new Date());
    if (asOf.slice(0, 10) >= session) return "";
    return formatDate(asOf, locale, { ...(asOf.slice(0, 4) === today.slice(0, 4) ? {} : { year: "numeric" }), month: "short", day: "numeric", timeZone: "UTC" });
  }, [asOf, locale, quote]);
  const scoreDate = useSyncExternalStore(watchResearchClock, getScoreDate, () => "");
  const score = data?.score;
  const valid = score != null && Number.isFinite(score) && score >= 0 && score <= 100;
  const breakdown = data?.scoreBreakdown;
  const title = t("技术评分", "Technical score");
  return <div className={cn(
    "mx-tech-score",
    compact
      ? "mx-tech-score-compact border-l border-border pl-7 [@media(max-width:700px)]:border-l-0 [@media(max-width:700px)]:border-t [@media(max-width:700px)]:pl-0 [@media(max-width:700px)]:pt-[22px]"
      : "[@media(max-width:1000px)]:grid [@media(max-width:1000px)]:grid-cols-2 [@media(max-width:1000px)]:gap-x-8 [@media(max-width:1000px)]:gap-y-0 [@media(max-width:700px)]:block",
  )}>
    <div className="mx-tech-heading flex items-center gap-2 [&_h2]:m-0 [&_h2]:text-[16px]"><h2>{compact
      // On the overview the title opens the full diagnosis.
      ? <button type="button" className={rankingLinkClass} onClick={() => update({ view: "technical", technicalView: "data" })}>{title}<ArrowRight size={16} aria-hidden="true" /></button>
      : title}</h2>
      <Help label={title}>
        <p>{t("50 分为中性起点，现有日线规则按趋势、动量、相对表现与量能加减分，最终限制在 0–100。波动风险单独展示；分数不是上涨概率，也不是买卖建议。", "The existing daily-bar rules start at 50, then add trend, momentum, relative-performance and volume contributions, capped at 0–100. Volatility is separate. This is not an upside probability or a trade recommendation.")}</p>
        <p>{t("评分使用其标注日期的日线，不随图表的历史拖动或粒度选择而改变。", "The score uses daily bars as of its own date, independent of chart navigation and interval.")}</p>
        {breakdown && <p>{t("可用评分依据", "Available scoring inputs")} {breakdown.availableSignals}/{breakdown.totalSignals} · {t("缺失项不计分", "Missing inputs add no points")}</p>}
      </Help>
    </div>
    {/* The latest session is the normal state; an older score names its date. */}
    {scoreDate && <time className="mx-tech-asof mt-2.5 block text-[12px] text-muted-foreground [@media(max-width:1000px)]:col-start-1" dateTime={asOf}>{scoreDate}</time>}
    {pending && !data ? <Pending /> : <>
      <div className={cn(
        "mx-tech-number mt-6 flex items-baseline gap-2 tabular-nums [@media(max-width:1000px)]:col-start-1",
        !compact && "[@media(max-width:700px)]:mt-4 [@media(max-width:700px)]:inline-flex",
      )}><strong className={cn("text-[4rem] leading-none font-[650] tracking-[-.03em] phone-viewport:font-semibold", !compact && "[@media(max-width:700px)]:text-[3.25rem]")}>{valid ? number(score, 0) : "—"}</strong>{valid && <span className="text-[18px] text-muted-foreground">/ 100</span>}</div>
      <p className={cn(
        "mx-tech-state mt-3 mb-6 text-[18px] font-semibold [@media(max-width:1000px)]:col-start-1",
        !compact && "[@media(max-width:700px)]:mt-0 [@media(max-width:700px)]:mb-0 [@media(max-width:700px)]:ml-4 [@media(max-width:700px)]:inline-block [@media(max-width:700px)]:align-baseline",
      )}>{data && valid ? stateName(data, t) : t("暂无技术评分", "Technical score unavailable")}</p>
      {!compact && valid && <div className="mx-tech-scale [@media(max-width:1000px)]:col-start-1 [@media(max-width:700px)]:hidden" aria-hidden="true"><Progress value={score} className="inline-flex w-full [&_[data-slot=progress-track]]:h-[5px] [&_[data-slot=progress-indicator]]:bg-foreground [&_[data-slot=progress-indicator]]:transition-none forced-colors:[&_[data-slot=progress-indicator]]:bg-[Highlight]" /><div className="mt-1 flex justify-between text-[12px] text-muted-foreground"><span>0</span><span>100</span></div></div>}
      {data && valid && !breakdown && <p className="mx-tech-status my-5 [@media(max-width:1000px)]:col-span-full">{data.scoreExplanationState === "mismatch"
        ? t("评分依据暂不可核对", "Score inputs cannot be reconciled") : t("评分依据尚未就绪", "Score inputs unavailable")}</p>}
      {breakdown && breakdown.availableSignals < breakdown.totalSignals && <span className={cn("mx-tech-coverage inline-block text-[12px] text-muted-foreground [@media(max-width:1000px)]:col-span-full", !compact && "[@media(max-width:700px)]:mt-2 [@media(max-width:700px)]:block")}>{t("部分依据", "Partial inputs")} · {breakdown.availableSignals}/{breakdown.totalSignals}</span>}
      {!compact && data && <div className="mx-tech-risk mt-7 border-t border-border pt-6 [@media(max-width:1000px)]:col-start-2 [@media(max-width:1000px)]:row-[5/8] [@media(max-width:1000px)]:m-0 [@media(max-width:1000px)]:pt-3 [@media(max-width:700px)]:mt-4 [@media(max-width:700px)]:pt-4"><div className="mx-tech-heading flex items-center gap-2 [&_h2]:m-0 [&_h2]:text-[16px] [&_h3]:m-0"><h3 className="text-[14px]">{t("波动风险", "Volatility")}</h3><Help label={t("波动风险", "Volatility")}>
        {t("ATR / 价格描述日线波动幅度，布林带宽度描述价格分散程度；两者不参与方向评分。", "ATR / price describes daily volatility and Bollinger bandwidth describes dispersion. Neither contributes to the directional score.")}
      </Help></div><dl className="mx-0 mt-[18px] mb-0 grid gap-4 [&>div]:flex [&>div]:justify-between [&>div]:gap-3 [&_dt]:text-[12px] [&_dt]:text-muted-foreground [&_dd]:m-0 [&_dd]:font-semibold [&_dd]:tabular-nums [@media(max-width:700px)]:grid-cols-2 [@media(max-width:700px)]:[&>div]:grid [@media(max-width:700px)]:[&>div]:gap-1.5"><div><dt>ATR / {t("价格", "price")}</dt><dd>{percent(data.atrPct)}</dd></div><div><dt>{t("布林带宽度", "Bollinger bandwidth")}</dt><dd>{percent(data.bollingerWidth)}</dd></div></dl></div>}
    </>}
  </div>;
}

function TechnicalDiagnosis({ data }: { data: ResearchLensSnapshot }) {
  const t = useCopy();
  const [opened, setOpened] = useState<string | null>("trend");
  const groupId = useId();
  const tech = data.technical;
  const breakdown = tech?.scoreBreakdown;
  if (!tech) return <Panel bare title={t("技术诊断", "Technical diagnosis")}><Empty title={t("技术诊断尚未就绪", "Technical diagnosis unavailable")} /></Panel>;
  return <Panel bare className="mx-tech-diagnosis [&_.mx-panel-heading]:mb-3" title={t("技术诊断", "Technical diagnosis")}
    help={t("每组右侧的数字是它对总分的影响：现有评分规则实际加减的分数，不是四个独立的百分制评分。缺失读数不参与评分；原始指标仍可展开查看。", "The number beside each group is its contribution to the total score: the points the existing scoring rules actually add or subtract, not four independent /100 scores. Missing readings add no points; original metrics remain available below.")}>
    {breakdown ? <div>{breakdown.groups.map((g) => {
      const open = opened === g.key;
      const id = `${groupId}-${g.key}`;
      const summary = g.factors.filter((f) => f.contribution != null && f.contribution !== 0)
        .sort((a, b) => Math.abs(b.contribution!) - Math.abs(a.contribution!))[0];
      return <section key={g.key} className="mx-tech-group border-b border-border" data-open={open}>
        {/* Accordion pattern: the heading holds the button, never the other way round. */}
        <h3 className="mx-tech-group-heading m-0 [font:inherit]"><Button variant="ghost" className="mx-tech-toggle [&>strong]:text-[20px] [&>strong]:tabular-nums w-full justify-start gap-4 whitespace-normal px-0 py-2.5 text-start max-[700px]:gap-3" aria-expanded={open} aria-controls={id} onClick={() => setOpened(open ? null : g.key)}>
          <span className="mx-tech-group-copy min-w-0 flex-1 wrap-anywhere"><span className="mx-tech-group-name block text-[15px] font-semibold">{t(...technicalGroups[g.key])}</span>
            {!open && summary && <span className="mx-tech-reason mt-1 block text-[13px] leading-[1.5] text-muted-foreground">{factorMeaning(summary, t)}</span>}</span>
          <strong className={impactTone(g.contribution)}>{g.contribution == null ? "—" : `${g.contribution > 0 ? "+" : ""}${g.contribution}`}</strong>
          {open ? <ChevronDown aria-hidden="true" size={18} /> : <ChevronRight aria-hidden="true" size={18} />}
        </Button></h3>
        <div id={id} hidden={!open} className="mx-tech-evidence pb-2.5 [&>div]:flex [&>div]:items-center [&>div]:justify-between [&>div]:gap-[18px] [&>div]:py-[5px] [&>div]:text-[13px] [&>div]:leading-[1.6] [&>div>span:last-child]:flex [&>div>span:last-child]:items-center [&>div>span:last-child]:gap-1.5 [&>div>span:last-child]:font-semibold [&>div>span:last-child]:whitespace-nowrap [&>div>span:last-child]:tabular-nums">{g.factors.map((f) => <div key={f.key}>
          <span>{factorMeaning(f, t)}</span><span className={impactTone(f.contribution)}>
            {f.contribution == null ? "—" : f.contribution > 0 ? <TrendingUp aria-hidden="true" size={16} /> : f.contribution < 0 ? <TrendingDown aria-hidden="true" size={16} /> : <Minus aria-hidden="true" size={16} />}
            {f.contribution == null ? t("缺失", "Missing") : `${f.contribution > 0 ? "+" : ""}${f.contribution}`}
          </span>
        </div>)}</div>
      </section>;
    })}<Disclosure variant="details" className="mx-tech-disclosure mt-1"><summary className={researchTechnicalDisclosureClass + " py-2.5"}>{t("评分合计", "Score accounting")}</summary>
      <p>{t("中性起点", "Neutral base")} {breakdown.baseScore} + {t("分项净影响", "Net effect")} {breakdown.rawScore - breakdown.baseScore} = {breakdown.rawScore}</p>
      {breakdown.clampAdjustment !== 0 && <p>{t("0–100 边界调整", "0–100 boundary adjustment")} {breakdown.clampAdjustment > 0 ? "+" : ""}{breakdown.clampAdjustment} → {breakdown.score}</p>}
    </Disclosure></div> : <Empty title={tech.scoreExplanationState === "mismatch" ? t("评分依据暂不可核对", "Score inputs cannot be reconciled") : t("评分依据尚未就绪", "Score inputs unavailable")} />}
    <Disclosure variant="details" className="mx-tech-disclosure mt-1"><summary className={researchTechnicalDisclosureClass + " py-2.5"}>{t("原始指标", "Original readings")}</summary><TechnicalView data={data} embedded /></Disclosure>
  </Panel>;
}

export function TechnicalWorkspace({ ticker, runId, snapshotId, data, pending, error, retry, seasonality }: {
  ticker: string; runId: string; snapshotId?: string; data?: ResearchLensSnapshot; pending: boolean; error: boolean; retry: () => void;
  /** A security's monthly seasonality, read below its diagnosis. */
  seasonality?: ReactNode;
}) {
  const t = useCopy();
  return <ResearchReading sections={seasonality ? technicalSections : technicalSections.slice(0, 2)} parameter="technicalView">
    <QueryReadStatus label={t("技术诊断", "Technical diagnosis")} failed={error && !data} ready={!!data} />
    <Card as="div" appearance="plain" className="mx-tech-workspace grid min-w-0 grid-cols-[minmax(0,1fr)_248px] [@media(max-width:1000px)]:grid-cols-1 rounded-[var(--radius-panel)] border border-panel-edge bg-card shadow-[var(--shadow-panel)] max-phone:shadow-none">
      <div id="research-price" className="mx-tech-main grid min-w-0 scroll-mt-[12px] grid-cols-1 gap-5 research-reading-narrow:scroll-mt-[56px]"><PriceHistory ticker={ticker} runId={runId} snapshotId={snapshotId} technical compactChart context={data} /></div>
      <Panel bare className="mx-tech-rail min-w-0 border-s border-border px-5 py-4 [@media(max-width:1000px)]:border-s-0 [@media(max-width:1000px)]:border-t [@media(max-width:1000px)]:[&_.mx-tech-heading]:col-start-1"><TechnicalScoreCard data={data?.technical} quote={data?.context?.quote} pending={pending} />{error && !data && <QueryError retry={retry} />}</Panel>
      <div id="research-data" className="mx-tech-diagnosis-slot col-span-full min-w-0 scroll-mt-[12px] research-reading-narrow:scroll-mt-[56px] border-t border-border [&>section]:px-5 [&>section]:pt-[18px] [&>section]:pb-2.5">{data ? <TechnicalDiagnosis data={data} />
        : <Panel bare title={t("技术诊断", "Technical diagnosis")}>{error ? <QueryError retry={retry} /> : pending ? <Pending /> : <Empty title="—" />}</Panel>}</div>
    </Card>
    {seasonality}
  </ResearchReading>;
}

/** Prefetch after the summary commits. Keep the screen reading deferred until the reader approaches. */
export function SeasonalitySection({ ticker, revision, preview, summaryReady, summaryRunId }: {
  ticker: string; revision?: string | null; preview: boolean; summaryReady: boolean; summaryRunId?: string;
}) {
  const t = useCopy();
  const { params } = useRouteState("push");
  const [box, near] = useApproached(params.get("technicalView") === "seasonality");
  const queryClient = useQueryClient();
  const lens = useQuery({ ...researchLensQuery(ticker, "technical", revision, "seasonality", preview), enabled: near });
  const [printing, setPrinting] = useState(false);
  const benchmark = params.get("seasonBenchmark") ?? "none";
  const benchmarkRevision = revision ?? summaryRunId;
  // The idle fetch shares this observer's lifetime. Other charts keep their own observers.
  useQuery({
    ...seasonalityBenchmarkQuery(benchmark, benchmarkRevision),
    enabled: false,
    subscribed: benchmark !== "none",
    notifyOnChangeProps: [],
  });
  const canPrint = summaryRunId !== undefined && !lens.isPlaceholderData && lens.data?.runId === summaryRunId;

  useEffect(() => {
    if (near || !summaryReady) return;
    const prefetch = () => {
      void queryClient.prefetchQuery(researchLensQuery(ticker, "technical", revision, "seasonality", preview, "low"));
      if (benchmark !== "none") {
        void queryClient.prefetchQuery(seasonalityBenchmarkQuery(benchmark, benchmarkRevision, "low"));
      }
    };
    if (typeof window.requestIdleCallback === "function") {
      const id = window.requestIdleCallback(prefetch, { timeout: 1_000 });
      return () => window.cancelIdleCallback(id);
    }
    const id = window.setTimeout(prefetch, 150);
    return () => window.clearTimeout(id);
  }, [benchmark, benchmarkRevision, near, preview, queryClient, revision, summaryReady, ticker]);

  useLayoutEffect(() => {
    if (near || !canPrint) return;
    // Native print snapshots the DOM synchronously. Use the already-cached reading.
    const beforePrint = () => flushSync(() => setPrinting(true));
    const afterPrint = () => setPrinting(false);
    window.addEventListener("beforeprint", beforePrint);
    window.addEventListener("afterprint", afterPrint);
    return () => {
      window.removeEventListener("beforeprint", beforePrint);
      window.removeEventListener("afterprint", afterPrint);
    };
  }, [canPrint, near]);

  return <div id="research-seasonality" className="print:block print:data-print-unavailable:hidden print:[&>.mx-panel+.mx-panel]:[margin-block-start:var(--spacing-mx-md)]" ref={box} data-print-unavailable={near && !!lens.data && !canPrint || undefined}>
    <QueryReadStatus key={ticker} label={t("月度季节性", "Monthly seasonality")} failed={near && lens.isError && !lens.data} ready={near && !!lens.data} error={lens.error} />
    {(near || (printing && canPrint)) && lens.data ? <Seasonality data={lens.data} revision={revision} printing={printing} />
      : <Panel title={t("月度季节性", "Monthly seasonality")}>
        {near && lens.isError ? <QueryError retry={lens.refetch} error={lens.error} /> : <Pending shape="chart" height={300} quiet />}
      </Panel>}
  </div>;
}
