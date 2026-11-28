"use client";

import type { ResearchLensSnapshot, TechnicalScoreSummary } from "@/lib/types";
import { ArrowRight, ChevronDown, ChevronRight, Minus, TrendingDown, TrendingUp } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useCallback, useId, useState, useSyncExternalStore, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { useLocale } from "@/components/locale-provider";
import { formatDate } from "@/ui/formatters";
import { number, percent } from "./data";
import { Empty, Help, Panel, Pending, QueryError, QueryReadStatus, useCopy } from "./foundation";
import { PriceHistory } from "./research-price";
import { TechnicalView } from "./research-company";
import { researchLensQuery } from "./research-queries";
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
  return <div className={`mx-tech-score ${compact ? "mx-tech-score-compact" : ""}`}>
    <div className="mx-tech-heading"><h2>{compact
      // On the overview the title opens the full diagnosis.
      ? <button type="button" className="mx-ranking-link" onClick={() => update({ view: "technical", technicalView: "data" })}>{title}<ArrowRight size={16} aria-hidden="true" /></button>
      : title}</h2>
      <Help label={title}>
        <p>{t("50 分为中性起点，现有日线规则按趋势、动量、相对表现与量能加减分，最终限制在 0–100。波动风险单独展示；分数不是上涨概率，也不是买卖建议。", "The existing daily-bar rules start at 50, then add trend, momentum, relative-performance and volume contributions, capped at 0–100. Volatility is separate. This is not an upside probability or a trade recommendation.")}</p>
        <p>{t("评分使用其标注日期的日线，不随图表的历史拖动或粒度选择而改变。", "The score uses daily bars as of its own date, independent of chart navigation and interval.")}</p>
        {breakdown && <p>{t("可用评分依据", "Available scoring inputs")} {breakdown.availableSignals}/{breakdown.totalSignals} · {t("缺失项不计分", "Missing inputs add no points")}</p>}
      </Help>
    </div>
    {/* The latest session is the normal state; an older score names its date. */}
    {scoreDate && <time className="mx-tech-asof" dateTime={asOf}>{scoreDate}</time>}
    {pending && !data ? <Pending /> : <>
      <div className="mx-tech-number"><strong>{valid ? number(score, 0) : "—"}</strong>{valid && <span>/ 100</span>}</div>
      <p className="mx-tech-state">{data && valid ? stateName(data, t) : t("暂无技术评分", "Technical score unavailable")}</p>
      {!compact && valid && <div className="mx-tech-scale" aria-hidden="true"><Progress value={score} className="inline-flex w-full [&_[data-slot=progress-track]]:h-[5px] [&_[data-slot=progress-indicator]]:bg-foreground [&_[data-slot=progress-indicator]]:transition-none forced-colors:[&_[data-slot=progress-indicator]]:bg-[Highlight]" /><div><span>0</span><span>100</span></div></div>}
      {data && valid && !breakdown && <p className="mx-tech-status">{data.scoreExplanationState === "mismatch"
        ? t("评分依据暂不可核对", "Score inputs cannot be reconciled") : t("评分依据尚未就绪", "Score inputs unavailable")}</p>}
      {breakdown && breakdown.availableSignals < breakdown.totalSignals && <span className="mx-tech-coverage">{t("部分依据", "Partial inputs")} · {breakdown.availableSignals}/{breakdown.totalSignals}</span>}
      {!compact && data && <div className="mx-tech-risk"><div className="mx-tech-heading"><h3>{t("波动风险", "Volatility")}</h3><Help label={t("波动风险", "Volatility")}>
        {t("ATR / 价格描述日线波动幅度，布林带宽度描述价格分散程度；两者不参与方向评分。", "ATR / price describes daily volatility and Bollinger bandwidth describes dispersion. Neither contributes to the directional score.")}
      </Help></div><dl><div><dt>ATR / {t("价格", "price")}</dt><dd>{percent(data.atrPct)}</dd></div><div><dt>{t("布林带宽度", "Bollinger bandwidth")}</dt><dd>{percent(data.bollingerWidth)}</dd></div></dl></div>}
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
  return <Panel bare className="mx-tech-diagnosis" title={t("技术诊断", "Technical diagnosis")}
    help={t("每组右侧的数字是它对总分的影响：现有评分规则实际加减的分数，不是四个独立的百分制评分。缺失读数不参与评分；原始指标仍可展开查看。", "The number beside each group is its contribution to the total score: the points the existing scoring rules actually add or subtract, not four independent /100 scores. Missing readings add no points; original metrics remain available below.")}>
    {breakdown ? <div>{breakdown.groups.map((g) => {
      const open = opened === g.key;
      const id = `${groupId}-${g.key}`;
      const summary = g.factors.filter((f) => f.contribution != null && f.contribution !== 0)
        .sort((a, b) => Math.abs(b.contribution!) - Math.abs(a.contribution!))[0];
      return <section key={g.key} className="mx-tech-group" data-open={open}>
        {/* Accordion pattern: the heading holds the button, never the other way round. */}
        <h3 className="mx-tech-group-heading"><Button variant="ghost" className="mx-tech-toggle w-full justify-start gap-4 whitespace-normal px-0 py-2.5 text-start max-[700px]:gap-3" aria-expanded={open} aria-controls={id} onClick={() => setOpened(open ? null : g.key)}>
          <span className="mx-tech-group-copy"><span className="mx-tech-group-name">{t(...technicalGroups[g.key])}</span>
            {!open && summary && <span className="mx-tech-reason">{factorMeaning(summary, t)}</span>}</span>
          <strong className={impactTone(g.contribution)}>{g.contribution == null ? "—" : `${g.contribution > 0 ? "+" : ""}${g.contribution}`}</strong>
          {open ? <ChevronDown aria-hidden="true" size={18} /> : <ChevronRight aria-hidden="true" size={18} />}
        </Button></h3>
        <div id={id} hidden={!open} className="mx-tech-evidence">{g.factors.map((f) => <div key={f.key}>
          <span>{factorMeaning(f, t)}</span><span className={impactTone(f.contribution)}>
            {f.contribution == null ? "—" : f.contribution > 0 ? <TrendingUp aria-hidden="true" size={16} /> : f.contribution < 0 ? <TrendingDown aria-hidden="true" size={16} /> : <Minus aria-hidden="true" size={16} />}
            {f.contribution == null ? t("缺失", "Missing") : `${f.contribution > 0 ? "+" : ""}${f.contribution}`}
          </span>
        </div>)}</div>
      </section>;
    })}<details className="mx-details mx-tech-disclosure"><summary>{t("评分合计", "Score accounting")}</summary>
      <p>{t("中性起点", "Neutral base")} {breakdown.baseScore} + {t("分项净影响", "Net effect")} {breakdown.rawScore - breakdown.baseScore} = {breakdown.rawScore}</p>
      {breakdown.clampAdjustment !== 0 && <p>{t("0–100 边界调整", "0–100 boundary adjustment")} {breakdown.clampAdjustment > 0 ? "+" : ""}{breakdown.clampAdjustment} → {breakdown.score}</p>}
    </details></div> : <Empty title={tech.scoreExplanationState === "mismatch" ? t("评分依据暂不可核对", "Score inputs cannot be reconciled") : t("评分依据尚未就绪", "Score inputs unavailable")} />}
    <details className="mx-details mx-tech-disclosure"><summary>{t("原始指标", "Original readings")}</summary><TechnicalView data={data} embedded /></details>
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
    <Card as="div" appearance="plain" className="mx-tech-workspace rounded-[var(--radius-panel)] border border-panel-edge bg-card shadow-[var(--shadow-panel)] max-phone:shadow-none">
      <div id="research-price" className="mx-tech-main"><PriceHistory ticker={ticker} runId={runId} snapshotId={snapshotId} technical compactChart context={data} /></div>
      <Panel bare className="mx-tech-rail"><TechnicalScoreCard data={data?.technical} quote={data?.context?.quote} pending={pending} />{error && !data && <QueryError retry={retry} />}</Panel>
      <div id="research-data" className="mx-tech-diagnosis-slot">{data ? <TechnicalDiagnosis data={data} />
        : <Panel bare title={t("技术诊断", "Technical diagnosis")}>{error ? <QueryError retry={retry} /> : pending ? <Pending /> : <Empty title="—" />}</Panel>}</div>
    </Card>
    {seasonality}
  </ResearchReading>;
}

/** Monthly seasonality loads as the reader approaches it, or at once when a link opens it. */
export function SeasonalitySection({ ticker, revision, preview }: { ticker: string; revision?: string | null; preview: boolean }) {
  const t = useCopy();
  const { params } = useRouteState("push");
  const [box, near] = useApproached(params.get("technicalView") === "seasonality");
  const lens = useQuery({ ...researchLensQuery(ticker, "technical", revision, "seasonality", preview), enabled: near });
  return <div id="research-seasonality" ref={box}>
    <QueryReadStatus key={ticker} label={t("月度季节性", "Monthly seasonality")} failed={lens.isError && !lens.data} ready={!!lens.data} error={lens.error} />
    {lens.data ? <Seasonality data={lens.data} revision={revision} />
      : <Panel title={t("月度季节性", "Monthly seasonality")}>
        {lens.isError ? <QueryError retry={lens.refetch} error={lens.error} /> : <Pending shape="chart" height={300} quiet />}
      </Panel>}
  </div>;
}
