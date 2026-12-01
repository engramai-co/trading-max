"use client";

import { ArrowRight, ChevronRight } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import type { ComponentProps, ReactNode } from "react";
import { useLocale } from "@/components/locale-provider";
import { Button, buttonVariants } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { Holding } from "@/lib/types";
import { formatCalendarDate, formatDateTime } from "@/ui/formatters";
import { currency, number, percent, tone } from "./data";
import { ClosedMarket } from "./closed-market";
import { signedPounds } from "./day-drivers";
import { Facts, Help, Instrument, Metric, Tag, useCopy } from "./foundation";
import { etfDetailQuery, etfPortfolioQuery, fieldEvidence, findETF, overlapDisplay, trackingDisplay } from "./etf-data";
import { researchLensQuery } from "./research-queries";
import { EvidenceReading, useEvidenceTime } from "./etf-reading";
import { holdingQuantityUnit, holdingQuote, holdingWeightBasis } from "./holding-detail-data";
import Link from "./link";
import { holdingDetailNameClass } from "./holdings-styles";

function PositionMove({ label, amount, ratio, closed }: {
  label: string;
  amount: number | null | undefined;
  ratio: number | null | undefined;
  closed?: boolean;
}) {
  const amountTone = tone(amount);
  const ratioTone = tone(ratio);
  return (
    <div>
      <dt>{label}</dt>
      <dd>
        <strong className={!closed && amountTone ? "mx-" + amountTone : undefined}>
          {closed ? <ClosedMarket /> : amount == null ? "—" : signedPounds(amount)}
        </strong>
        {!closed && ratio != null && (
          <small>{" · "}<span className={ratioTone && "mx-" + ratioTone}>{percent(ratio, true, 2)}</span></small>
        )}
      </dd>
    </div>
  );
}

function PositionDisclosure({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Collapsible className="mx-position-calculation border-y border-y-border">
      <CollapsibleTrigger render={<Button variant="ghost" fullWidth
        className="group/disclosure justify-start gap-1 px-0 text-xs whitespace-normal text-start hover:text-link" />}>
        <ChevronRight size={12} aria-hidden="true" className="group-data-[panel-open]/disclosure:rotate-90" />
        {label}
      </CollapsibleTrigger>
      <CollapsibleContent keepMounted>{children}</CollapsibleContent>
    </Collapsible>
  );
}

export function HoldingDetail({ holding, account, positionAsOf, runId, today, now }: {
  holding: Holding;
  account: string;
  positionAsOf?: string | null;
  runId?: string;
  today: string;
  now: number;
}) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const quote = holdingQuote(holding);
  const researchHref = "/research?ticker=" + encodeURIComponent(holding.researchTicker ?? holding.ticker);
  const rate = holding.snapshotFxRateNativePerGbp;
  const calculation: ComponentProps<typeof Facts>["rows"] = [
    [t("原始报价", "Raw quote"), quote.raw],
  ];
  if (quote.pence) calculation.push([t("单位换算", "Unit conversion"), "100 GBX = £1"]);
  if (quote.foreign) {
    calculation.push(
      [t("快照隐含汇率", "Implied FX rate"), rate != null && Number.isFinite(rate) && rate > 0
        ? `1 GBP = ${rate.toFixed(4)} ${holding.priceCurrency}`
        : "—"],
      [t("汇率影响", "FX impact"), currency(holding.fxImpactGbp, "GBP", 2)],
    );
  }
  calculation.push([
    t("持仓快照", "Position snapshot"),
    positionAsOf ? <time dateTime={positionAsOf}>{formatDateTime(positionAsOf, locale, timeZone, now)}</time> : t("时间未提供", "Time unavailable"),
  ]);
  const day = holding.dayChangeClosedOn ?? holding.dayChangeDate;
  const dayDate = day && formatCalendarDate(day, locale, now);
  // The numeric move uses the account's date; a closure uses the exchange's date.
  const dayLabel = !dayDate ? t("当日变动", "Day change") : day === today
    ? t("今日", "Today")
    : locale === "zh" ? `${dayDate}变动` : `${dayDate} change`;
  const listing = holding.listingMarket === "US" ? t("美国", "US") : holding.listingMarket ?? undefined;
  const unit = holdingQuantityUnit(holding.isFund, locale, holding.quantity);
  const quantity = number(holding.quantity, 5);
  const weight = percent(holding.allocationPct);
  const weightLabel = t("组合占比", "Portfolio weight");
  const dilutedCostLabel = holding.isFund ? t("摊薄成本 / 份", "Diluted cost / unit") : t("摊薄成本 / 股", "Diluted cost / share");
  return (
    <div className={"mx-position-detail grid gap-mx-lg tabular-nums [&_.mx-number-value]:whitespace-nowrap [&_.mx-instrument_strong]:text-[15px] [&_.mx-instrument-listing]:text-[0.75rem] [&_.mx-instrument-listing]:font-medium [&_.mx-instrument-listing]:text-muted-foreground phone-viewport:[&_.mx-facts>div]:py-3 " + holdingDetailNameClass}>
      <Instrument
        ticker={holding.ticker}
        name={holding.name}
        isin={holding.fundIsin}
        listing={listing}
        detail={<span className="mx-position-account mt-1 block text-[0.75rem] font-medium text-muted-foreground">{account}</span>}
      />
      <div className="mx-position-summary grid grid-cols-[repeat(auto-fit,minmax(min(100%,max(145px,9.0625rem)),1fr))] gap-x-5 gap-y-3 tabular-nums">
        <Metric label={t("券商快照报价", "Broker snapshot price")} value={quote.price}
          note={positionAsOf ? <time dateTime={positionAsOf}>{formatDateTime(positionAsOf, locale, timeZone, now)}</time> : t("时间未提供", "Time unavailable")} />
        <Metric label={t("买入总成本", "Total purchase cost")} value={currency(holding.costGbp, "GBP", 2)} />
        <Metric label={<Help label={weightLabel} triggerContent={weightLabel}>
          <p>{holdingWeightBasis(locale)}</p>
        </Help>} value={weight} />
      </div>
      <div className="mx-position-impact grid gap-mx-md border-b border-b-border pb-mx-md phone-viewport:gap-3">
        <Metric label={t("当前市值", "Current market value")} value={currency(holding.currentValueGbp, "GBP", 2)} />
        <dl className={[
          "mx-position-moves m-0 grid gap-1",
          "[&>div]:flex [&>div]:flex-wrap [&>div]:items-baseline [&>div]:justify-between [&>div]:gap-2",
          "[&_dt]:text-[12px] [&_dt]:text-muted-foreground [&_dd]:m-0 [&_dd]:ms-auto [&_dd]:text-right [&_dd_strong]:whitespace-nowrap [&_dd_small]:whitespace-nowrap",
          "[&_strong]:text-[24px] [&_strong]:leading-[1.4] [&_strong]:font-[550] [&_small]:text-[12px]",
          "phone-viewport:[&_strong]:text-[20px] phone-viewport:[&_strong]:leading-[1.25] phone-viewport:[&_strong]:font-semibold",
        ].join(" ")}>
          <PositionMove label={dayLabel} amount={holding.dayChangeGbp} ratio={holding.dayChangePct} closed={Boolean(holding.dayChangeClosedOn)} />
          <PositionMove label={t("浮动盈亏", "Unrealised P&L")} amount={holding.pnlGbp} ratio={holding.pnlPct} />
        </dl>
      </div>
      <Facts rows={[
        [t("持有数量", "Quantity"), quantity === "—" ? quantity : `${quantity} ${unit}`],
        ...(quote.dilutedCost === "—" ? [] : [[
          <span key="diluted-cost" className="mx-position-cost-label inline-flex items-center gap-[5px]">
            {dilutedCostLabel}
            <Help label={t("摊薄成本", "Diluted cost")}>
              {t("计入已实现交易与回收资金，可能不同于券商买入均价。", "Includes realised trades and recovered capital; it may differ from broker purchase cost.")}
            </Help>
          </span>,
          quote.dilutedCost,
        ]] satisfies ComponentProps<typeof Facts>["rows"]),
      ]} />
      {holding.isFund && runId ? <FundPosition holding={holding} runId={runId} />
        : !holding.isFund && <NextStockEvent ticker={holding.ticker} runId={runId} today={today} now={now} />}
      <PositionDisclosure label={t("报价与计算", "Quote and calculation")}>
        <Facts rows={calculation} />
      </PositionDisclosure>
      <div className="mx-position-actions flex flex-wrap gap-mx-sm [&>a]:grow phone-viewport:[&>a]:h-[44px]">
        <Link href={researchHref} data-slot="button" className={buttonVariants()}>
          {t("查看研究", "View research")}
          <ArrowRight size={16} aria-hidden="true" />
        </Link>
        {holding.isFund && (
          <Link href={researchHref + "&view=fundamentals"} data-slot="button" className={buttonVariants({ variant: "secondary" })}>
            {t("查看基金持仓", "View fund holdings")}
          </Link>
        )}
      </div>
    </div>
  );
}


function NextStockEvent({ ticker, runId, today, now }: { ticker: string; runId?: string; today: string; now: number }) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const { data } = useQuery(researchLensQuery(ticker, "overview", runId, "summary"));
  const date = data?.nextEarningsDate;
  if (!date || date < today) return null;
  const label = t("下次财报", "Next earnings");
  const displayedDate = formatCalendarDate(date, locale, now);
  return <Facts rows={[[label, <Help key="earnings" label={label}
    triggerLabel={label + " · " + displayedDate}
    triggerContent={<time dateTime={date}>{displayedDate}</time>}>
    <p>{t("研究快照", "Research snapshot")} · <time dateTime={data.generatedAt}>
      {formatDateTime(data.generatedAt, locale, timeZone, now)}
    </time></p>
  </Help>]]} />;
}

function FundPosition({ holding, runId }: { holding: Holding; runId: string }) {
  const t = useCopy();
  const when = useEvidenceTime();
  const portfolio = useQuery({ ...etfPortfolioQuery(runId), enabled: !holding.fundIsin });
  const summary = portfolio.data?.runId === runId ? findETF(portfolio.data.funds, holding.ticker) : undefined;
  const isin = holding.fundIsin || summary?.isin || "";
  const detail = useQuery({ ...etfDetailQuery(runId, isin), enabled: Boolean(isin) });
  const current = detail.data?.runId === runId ? detail.data : undefined;
  const reading = current?.reading ?? summary;
  const tracking = trackingDisplay(reading, t, when);
  const overlap = overlapDisplay(reading, t, when);
  const missing = t("暂无", "Unavailable");
  const fee = reading?.expenseRatio == null ? missing : percent(reading.expenseRatio, false, 2);
  const feeLabel = reading?.feeBasis === "OCF" ? t("持续费用率", "Ongoing charge") : t("总费用率", "Total expense ratio");
  const feeEvidence = fieldEvidence(feeLabel, fee, reading?.evidence?.expense_ratio, t, when);
  const holdings = current?.holdings;
  const top = [...(holdings?.holdings ?? [])].filter((item) => item.weightPct > 0)
    .sort((a, b) => b.weightPct - a.weightPct).slice(0, 10);
  const income = reading?.incomeUse === "Accumulating" ? t("累积", "Accumulating")
    : reading?.incomeUse === "Distributing" ? t("派息", "Distributing") : reading?.incomeUse;
  const fundRows: ComponentProps<typeof Facts>["rows"] = [];
  const unavailable: string[] = [];
  if (reading?.indexName) fundRows.push([t("跟踪指数", "Tracked index"), reading.indexName]);
  else unavailable.push(t("跟踪指数", "tracked index"));
  if (fee !== missing) fundRows.push([feeLabel, <EvidenceReading key="fee" display={fee} description={feeEvidence} basisLabel={feeLabel} />]);
  else unavailable.push(feeLabel);
  if (income) fundRows.push([t("收益分配", "Income use"), income]);
  else unavailable.push(t("收益分配", "income use"));
  if (tracking.display !== missing) fundRows.push([t("一年跟踪差", "1-year tracking difference"), <EvidenceReading key="tracking" basisLabel={t("一年跟踪差", "1-year tracking difference")} {...tracking} />]);
  else unavailable.push(t("一年跟踪差", "1-year tracking difference"));
  if (reading?.overlap?.value != null) fundRows.push([t("组合重叠", "Portfolio overlap"), <EvidenceReading key="overlap" basisLabel={t("组合重叠", "Portfolio overlap")} {...overlap} />]);
  else unavailable.push(t("组合重叠", "portfolio overlap"));
  return (
    <>
      {fundRows.length > 0 && <Facts rows={fundRows} />}
      {unavailable.length > 0 && <p className="mx-muted">{t("基金资料未齐：", "Fund data missing: ")}{unavailable.join(t("、", ", "))}</p>}
      <PositionDisclosure label={t("基金底层持仓", "Underlying holdings")}>
        {reading?.holdingsState === "holdings-stale" && <Tag tone="warn">{t("持仓未更新", "Holdings stale")}</Tag>}
        {top.length ? <>
          <Help label={t("发行商持仓权重", "Issuer holdings weights")}>
            <p>{[reading?.issuer, holdings?.asOf
              ? t("截至 ", "As of ") + when(holdings.asOf) : t("日期未披露", "Effective date undisclosed")].filter(Boolean).join(" · ")}</p>
          </Help>
          <Facts rows={top.map(item => [item.name || item.ticker || item.isin, percent(item.weightPct / 100, false, 2)])} />
        </> : <p role="status">{
          detail.isFetching || portfolio.isFetching ? t("正在读取已发布持仓…", "Loading published holdings…")
            : reading?.holdingsState === "data-failed" || detail.isError ? t("持仓数据读取失败", "Holdings data failed")
            : t("暂无持仓披露", "No holdings disclosure")
        }</p>}
      </PositionDisclosure>
    </>
  );
}
