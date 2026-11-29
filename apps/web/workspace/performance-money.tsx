"use client";

import { useLocale } from "@/components/locale-provider";
import type { Money } from "@/lib/portfolio/prepared";
import type { NavPoint } from "@/lib/types";
import { formatDate } from "@/ui/formatters";
import { EstimateTag, HistoryBasis, estimateCoverage } from "./history-coverage";
import { Metric, Tag, useCopy } from "./foundation";
import { moneyEquation, signedPnl } from "./money-readings";

export const moneyEquationClassName = [
  "mt-3 grid max-w-224 grid-cols-4 gap-4 border-y border-border py-3 text-end",
  "max-phone:mt-(--mx-space-items) max-phone:grid-cols-1 max-phone:gap-(--mx-space-tight) max-phone:py-(--mx-space-group)",
].join(" ");

const equationReadings = [
  "mx-0 mb-0 [&_dt]:text-[0.75rem] [&_dt]:text-muted-foreground",
  "[&_dd]:mx-0 [&_dd]:mt-1 [&_dd]:mb-0 [&_dd]:min-w-0 [&_dd]:overflow-x-auto [&_dd]:text-[1rem]",
  "[&_dd]:font-semibold [&_dd]:whitespace-nowrap [&_dd]:tabular-nums",
  "max-phone:[&>div]:flex max-phone:[&>div]:items-baseline max-phone:[&>div]:justify-between",
  "max-phone:[&>div]:gap-(--mx-space-group) max-phone:[&>div]:text-start",
  "max-phone:[&_dd]:mt-0 max-phone:[&_dd]:text-end max-phone:[&_dd]:text-[0.875rem]",
].join(" ");

export function citedMoneyAmount(money: Money, field: string | null) {
  switch (field) {
    case "/data/opening_value_gbp": return money.opening;
    case "/data/ending_value_gbp": return money.ending;
    case "/data/net_contributions_gbp": return money.contributions;
    case "/data/max_money_drawdown_gbp": return money.maxDrawdown;
    case "/data/period_pnl_gbp": return money.pnl;
    default: return null;
  }
}

export function CitedMoneyAmount({ money, field }: { money: Money; field: string }) {
  const t = useCopy();
  const value = citedMoneyAmount(money, field);
  if (value == null || field === "/data/period_pnl_gbp") return null;
  const labels: Record<string, string> = {
    "/data/opening_value_gbp": t("期初价值", "Opening value"),
    "/data/ending_value_gbp": t("期末价值", "Ending value"),
    "/data/net_contributions_gbp": t("净入金", "Net deposits"),
    "/data/max_money_drawdown_gbp": t("最大盈亏回撤", "Max P&L drawdown"),
  };
  return <div data-cited-money=""><Metric label={labels[field]} value={signedPnl(value).amount} /></div>;
}

export function MoneySummary({ money, points }: { money: Money; points: NavPoint[] }) {
  const t = useCopy();
  const pnl = signedPnl(money.pnl);
  const equation = moneyEquation(money);
  const label = t("区间净盈亏", "Period net P&L");
  const help = (
    <>
      <p>{t(
        "净盈亏剔除出入金。“占期初价值 %”把金额变化除以期初价值，不是投资收益率。回撤从区间内净盈亏的高点算起，是否修复以已有记录为准。",
        "Net P&L excludes deposits and withdrawals. “% of opening value” divides changes by the opening value; it is not an investment return. Drawdown runs from the period’s P&L high, and recovery follows the available records.",
      )}</p>
      <HistoryBasis />
    </>
  );
  // With estimates, the amber tag is the figure's one help trigger; otherwise the figure keeps its own.
  const estimated = estimateCoverage(points).estimated > 0;
  return (
    <div className="mx-money-summary grid gap-2 mb-[27px] phone-viewport:gap-(--mx-space-group) phone-viewport:mb-(--mx-space-heading)" data-period-net-pnl="">
      <Metric
        large
        label={estimated ? <>{label}<EstimateTag points={points}>{help}</EstimateTag></> : label}
        value={pnl.amount}
        tone={pnl.tone}
        {...(estimated ? {} : { help, helpLabel: label })}
      />
      {equation && (
        <dl className={moneyEquationClassName + " " + equationReadings}>
          <div><dt>{t("期初价值", "Opening value")}</dt><dd>{equation.opening}</dd></div>
          <div><dt>{t("净入金", "Net deposits")}</dt><dd>{equation.contributions.operator} {equation.contributions.amount}</dd></div>
          <div><dt>{t("净盈亏", "Net P&L")}</dt><dd>{equation.pnl.operator} {equation.pnl.amount}</dd></div>
          <div><dt>{t("期末价值", "Ending value")}</dt><dd>{equation.operator} {equation.ending}</dd></div>
        </dl>
      )}
    </div>
  );
}

export function MoneyDrawdown({ money }: { money: Money }) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const { amount, tone } = signedPnl(money.maxDrawdown);
  const episode = money.drawdownEpisode;
  const zone = (date: string) => date.includes("T") ? timeZone : "UTC";
  const day = (date: string) => formatDate(date, locale, { month: "short", day: "numeric", timeZone: zone(date) });
  const peakDay = episode ? day(episode.peak.date) : "";
  const troughDay = episode ? day(episode.trough.date) : "";
  const recoveryDay = episode?.recovery ? day(episode.recovery.date) : "";
  const clock = peakDay === troughDay || (recoveryDay !== "" && recoveryDay === troughDay);
  const renderDate = (point: NonNullable<Money["drawdownEpisode"]>["peak"]) => (
    <span className="mx-money-event flex items-baseline gap-1 whitespace-nowrap">
      <time dateTime={point.date}>
        {formatDate(point.date, locale, {
          year: "numeric", month: "short", day: "numeric", timeZone: zone(point.date),
          ...(clock && point.date.includes("T") ? { hour: "2-digit", minute: "2-digit", hourCycle: "h23" } : {}),
        })}
      </time>
      {point.estimated && <Tag tone="warn">{t("估算", "Estimate")}</Tag>}
    </span>
  );
  return (
    <div className="mx-money-drawdown flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[13px] phone-viewport:justify-between [&_h2]:m-0 [&_h2]:text-[length:inherit] [&_h2]:font-semibold">
      <h2>{t("最大盈亏回撤", "Max P&L drawdown")}</h2>
      <strong className={tone ? "mx-" + tone : undefined}>{amount}</strong>
      {episode && (
        <div className="mx-money-drawdown-dates flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[var(--mx-muted)] text-[12px] ms-auto phone-viewport:basis-full">
          <span className="sr-only">{t("从高点到低点", "Peak to trough")}</span>
          {renderDate(episode.peak)}
          <span aria-hidden="true">→</span>
          {renderDate(episode.trough)}
          {episode.recovery
            ? <span className="mx-money-event flex items-baseline gap-1 whitespace-nowrap">{t("已修复", "Recovered")} {renderDate(episode.recovery)}</span>
            : <span>{t("未修复", "Not recovered")}</span>}
        </div>
      )}
    </div>
  );
}
