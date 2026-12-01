"use client";

import { textLinkClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import type { components } from "@/lib/api-schema";
import type { ResearchLensSnapshot } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { useLocale } from "@/components/locale-provider";
import { queryOptions, useQuery, useQueryClient } from "@tanstack/react-query";
import { currency, number, percent, safeUrl } from "@/workspace/data";
import { object, readApi, str } from "./data";
import {
  fieldEvidence, overlapDisplay, signedPoints, trackingDisplay,
  type Copy, type ETFReading,
} from "./etf-data";
import { EvidenceReading, useEvidenceTime } from "./etf-reading";
import { EvidenceTable } from "./evidence-table";
import { Empty, Facts, Freshness, Help, Panel, Pending, QueryError, QueryReadStatus, Tag, UpdateFailure, useCopy } from "./foundation";
import Link from "./link";
import { researchIndexHref, useIndexCatalog } from "./market-indices-data";
import { DailyTrackingSeries, PremiumDiscountSeries } from "./research-fund-tracking-series";
import { researchPriceQuery } from "./research-queries";
import { etfEvidenceClass, etfReadingClass } from "./research-styles";
import { usFundRelation } from "./research-fund-reference";

const etfSummaryColumnClass = "[&:not(:first-child)]:[border-inline-start:1px_solid_var(--mx-border)] [&:not(:first-child)]:ps-[14px] phone-viewport:[&:not(:first-child)]:ps-[8px]";
const etfSummaryLabelClass = "text-(length:--mx-text-label) text-(color:--mx-muted)";
const etfSummaryValueClass = "m-0 mt-[4px] flex flex-wrap items-baseline gap-x-[8px] gap-y-[4px] text-[clamp(16px,2.1vw,24px)] font-[550] tabular-nums";

type Fund = components["schemas"]["FundResearch"];
type USFundPeer = components["schemas"]["USFundPeer"];

type Holding = components["schemas"]["FundHolding"];
type FundSize = components["schemas"]["FundSize"];
type FundMode = "overview" | "tracking" | "holdings" | "peers";

export function fundQuery(ticker: string, runId: string | undefined, detail: "profile" | "full" | "journal" | "peers" | "tracking" = "full") {
  return queryOptions({
    queryKey: ["research-fund", ticker, runId, detail],
    queryFn: ({ signal }) => readApi<Fund>(
      `/research/${encodeURIComponent(ticker)}/fund?detail=${detail}${runId ? "&runId=" + encodeURIComponent(runId) : ""}`, signal,
    ),
    staleTime: 60_000,
    retry: false,
  });
}

const absent = (t: Copy) => t("暂无", "Unavailable");
const formatSize = (size?: FundSize | null) => size ? currency(size.amount, size.currency, 0) : null;
const income = (value: string | null | undefined, t: Copy) => value === "Accumulating"
  ? t("累积", "Accumulating") : value === "Distributing" ? t("派息", "Distributing") : value ?? absent(t);
const hedge = (value: string | null | undefined, t: Copy) => value === "unhedged"
  ? t("未对冲", "Unhedged") : value ? value + t(" 对冲", " hedged") : absent(t);

function FundReading({ display, status }: { display: string; status?: string }) {
  return <span className={etfReadingClass}>
    <span>{display}</span>{status && <Tag tone="warn">{status}</Tag>}
  </span>;
}

function sourceLink(source: string | null | undefined, label: string) {
  return source && safeUrl(source) ? <a className={textLinkClass} href={source} target="_blank" rel="noreferrer">{label} ↗</a> : undefined;
}

function fundReading(fund: Fund): ETFReading {
  return fund.reading ?? {
    tickers: [fund.ticker], issuer: fund.issuer, indexName: fund.indexName,
    holdingsState: "no-holdings", tracking: fund.oneYearTracking ?? { state: "missing" },
    overlap: { state: "missing", datesValid: false },
  };
}

export function FundWorkbench({ data, mode, onExplore, usPeers = [] }: {
  data: ResearchLensSnapshot; mode: FundMode; onExplore: (ticker: string) => void;
  usPeers?: USFundPeer[];
}) {
  if (mode === "peers") return <>
    {usPeers.length > 0 && <USFundPeers peers={usPeers} />}
    <FundPeers data={data} separate={usPeers.length > 0} />
  </>;
  return <FundIssuerLens data={data} mode={mode} onExplore={onExplore} />;
}

function useSavedFund(ticker: string) {
  const client = useQueryClient();
  return client.getQueriesData<Fund>({ queryKey: ["research-fund", ticker] })
    .filter(([, value]) => value && value.state !== "pending" && (value.isin || value.indexName || value.profile))
    .sort(([a], [b]) => (client.getQueryState(b)?.dataUpdatedAt ?? 0) - (client.getQueryState(a)?.dataUpdatedAt ?? 0))[0]?.[1];
}

function FundUpdating({ fund }: { fund?: Fund }) {
  const t = useCopy();
  const rows: [string, string][] = [
    ...(fund?.isin ? [["ISIN", fund.isin] as [string, string]] : []),
    ...(fund?.indexName ? [[t("跟踪指数", "Tracked index"), fund.indexName] as [string, string]] : []),
    ...(fund?.issuer ? [[t("发行商", "Issuer"), fund.issuer] as [string, string]] : []),
    ...(fund?.shareCurrency ? [[t("份额币种", "Share-class currency"), fund.shareCurrency] as [string, string]] : []),
  ];
  return <Panel title={t("基金概况", "Fund profile")}>
    <p role="status" className="mx-muted">{t("基金研究正在更新。", "Fund research is updating.")}</p>
    {rows.length > 0 && <Facts rows={rows} />}
    {fund?.fetchedAt && <Freshness date={fund.fetchedAt} label={t("上次获取", "Last retrieved")} />}
  </Panel>;
}

export function FundPending({ ticker, runId }: { ticker: string; runId?: string }) {
  const query = useQuery(fundQuery(ticker, runId, "profile"));
  const saved = useSavedFund(ticker);
  return <><QueryReadStatus label={ticker} failed={query.isError}
    ready={!!query.data && query.data.state !== "pending" && !query.isError} error={query.error} />
    {query.isError && <QueryError error={query.error} retry={query.refetch} />}
    <FundUpdating fund={saved ?? query.data} /></>;
}

function FundIssuerLens({ data, mode, onExplore }: {
  data: ResearchLensSnapshot; mode: Exclude<FundMode, "peers">; onExplore: (ticker: string) => void;
}) {
  const query = useQuery(fundQuery(data.ticker, data.runId, mode === "holdings" ? "full" : mode === "tracking" ? "tracking" : "profile"));
  const saved = useSavedFund(data.ticker);
  const updating = query.isPending || query.data?.state === "pending";
  const status = <QueryReadStatus key={data.ticker + mode} label={data.ticker} failed={query.isError && !query.data && !saved}
    ready={!!query.data && !updating && !query.isError} error={query.error} />;
  if (!query.data && query.isError && !saved) return <>{status}<QueryError retry={query.refetch} error={query.error} /></>;
  if (updating) return <>{status}<FundUpdating fund={saved ?? query.data} /></>;
  const fund = query.data ?? saved;
  if (!fund) return <>{status}</>;
  return <>
    {status}
    {query.isError && <UpdateFailure updatedAt={query.dataUpdatedAt || Date.parse(fund.fetchedAt)} retry={query.refetch} />}
    {mode === "overview" ? <FundOverview fund={fund} data={data} />
      : mode === "tracking" ? <FundTracking fund={fund} />
        : <FundHoldings fund={fund} onExplore={onExplore} />}
  </>;
}

function UKReporting({ fund }: { fund: Fund }) {
  const t = useCopy();
  const when = useEvidenceTime();
  const status = fund.ukReportingFund;
  if (!status) return absent(t);
  const label = {
    reporting: t("已获批", "Approved"),
    ceased: t("已终止", "Ceased"),
    "effective-later": t("待生效", "Not yet effective"),
    "not-listed": t("未在名单中找到", "No register match"),
    unavailable: absent(t),
  }[status.state];
  const basis = status.ceasedOn && status.state === "ceased" ? status.ceasedOn : status.effectiveFrom;
  return <span className={etfEvidenceClass}>
    <span>{label}{basis && <> · <time dateTime={basis}>{when(basis)}</time></>}</span>
    <Help label={t("英国申报基金状态", "UK reporting fund status")}>
      <p>{t("HMRC 名单", "HMRC register")}{status.publicationDate && ` · ${when(status.publicationDate)}`}</p>
      {status.effectiveFrom && <p>{t("生效日期", "Effective from")} · {when(status.effectiveFrom)}</p>}
      {status.ceasedOn && <p>{t("终止日期", "Ceased on")} · {when(status.ceasedOn)}</p>}
      {status.evidence?.fetchedAt && <p>{t("读取于", "Fetched")} {when(status.evidence.fetchedAt)}</p>}
      <p>{sourceLink(status.evidence?.sourceUrl, t("HMRC 原始名单", "Original HMRC register"))}</p>
      <p>{t("含按英国开放政府许可 3.0 版使用的公共部门信息。", "Contains public sector information licensed under the Open Government Licence v3.0.")}</p>
    </Help>
  </span>;
}

function trackingReason(reading: ETFReading, t: Copy) {
  const tracking = reading.tracking;
  if (tracking.state !== "incomparable") return null;
  const currencyMismatch = tracking.currency && tracking.benchmarkCurrency && tracking.currency !== tracking.benchmarkCurrency;
  const hedgeMismatch = tracking.navHedging && tracking.benchmarkHedging && tracking.navHedging !== tracking.benchmarkHedging;
  if (currencyMismatch && hedgeMismatch) return t("币种及对冲口径不同", "Currency and hedging differ");
  if (currencyMismatch) return t("币种不同", "Different currencies");
  if (hedgeMismatch) return t("对冲口径不同", "Different hedging bases");
  return t("份额净值与基准口径未确认一致", "NAV and benchmark bases unconfirmed");
}

function FundOverview({ fund, data }: { fund: Fund; data: ResearchLensSnapshot }) {
  const t = useCopy(), reading = fundReading(fund);
  const when = useEvidenceTime();
  const { profile } = fund;
  const facts = profile?.evidence;
  const overlap = overlapDisplay(reading, t, when);
  const fee = fund.expenseRatio == null ? absent(t) : percent(fund.expenseRatio, false, 2);
  const tracking = trackingDisplay(reading, t, when);
  const reason = trackingReason(reading, t);
  const feeName = profile?.feeBasis === "OCF" ? t("持续费用率", "Ongoing charge") : t("总费用率", "Total expense ratio");
  const source = t("发行商原文", "Issuer source");
  const metrics = object(object(data.fundamentals).metrics);
  const matchingListing = profile?.listings?.find((item) => item.ticker === data.ticker);
  const shareSize = formatSize(profile?.shareClassSize) ?? absent(t);
  const fundSize = formatSize(profile?.fundSize) ?? absent(t);
  const shareSizeLabel = t("份额类别资产", "Share-class assets");
  const fundSizeLabel = t("基金资产", "Fund assets");
  return (
    <Panel title={t("基金概况", "Fund profile")} action={sourceLink(fund.sourceUrl, source)} help={<>
      <p>{fieldEvidence(shareSizeLabel, shareSize, facts?.share_class_size, t, when)}</p>
      <p>{fieldEvidence(fundSizeLabel, fundSize, facts?.fund_size, t, when)}</p>
    </>}>
      <dl className="mx-etf-summary m-0 mb-[12px] grid grid-cols-3 [border-bottom:1px_solid_var(--mx-border)] p-0 pb-[14px]">
        <div className={etfSummaryColumnClass}><dt className={etfSummaryLabelClass}>{t("跟踪质量", "Tracking quality")}</dt><dd className={etfSummaryValueClass}><EvidenceReading {...tracking} basisLabel={t("跟踪质量", "Tracking quality")} />{reason && <span className="text-xs/[1.5] font-normal text-muted-foreground">{reason}</span>}</dd></div>
        <div className={etfSummaryColumnClass}><dt className={etfSummaryLabelClass}>{t("交易摩擦", "Trading costs")}</dt><dd className={etfSummaryValueClass}>
          <span>{fee}</span>
          <Help label={t("交易摩擦口径", "Trading costs basis")}>
            <Facts rows={[
              [feeName, fieldEvidence(feeName, fee, facts?.expense_ratio, t, when).slice(feeName.length + 1)],
              [t("买卖价差", "Bid–ask spread"), absent(t)],
              [t("溢折价", "Premium / discount"), fund.premiumDiscount?.points.length
          ? sourceLink(fund.premiumDiscount.sourceUrl, t("发行商资料", "Issuer data")) : absent(t)],
            ]} />
          </Help>
        </dd></div>
        <div className={etfSummaryColumnClass}><dt className={etfSummaryLabelClass}>{t("组合重叠", "Portfolio overlap")}</dt><dd className={etfSummaryValueClass}>
          <FundReading {...overlap} />
          <Help label={t("重叠覆盖率", "Overlap coverage")}>{overlap.description}</Help>
        </dd></div>
      </dl>
      <Facts rows={[
        [t("跟踪指数", "Tracked index"), fund.indexName ?? absent(t)],
        ["ISIN", fund.isin ?? absent(t)],
        [t("收益分配", "Income use"), income(fund.incomeUse, t)],
        [t("注册地", "Domicile"), fund.domicile ?? absent(t)],
        [t("英国申报基金状态", "UK reporting fund status"), <UKReporting key="hmrc" fund={fund} />],
        [t("复制方式", "Replication"), [fund.replication, fund.methodology].filter(Boolean).join(" · ") || absent(t)],
        [t("汇率对冲", "Currency hedging"), hedge(fund.hedging, t)],
        [shareSizeLabel, shareSize],
        [fundSizeLabel, fundSize],
        [t("基金基础币种", "Fund base currency"), fund.baseCurrency ?? absent(t)],
        [t("份额币种", "Share-class currency"), fund.shareCurrency ?? absent(t)],
        [t("交易报价币种", "Listing quote currency"), matchingListing?.quoteCurrency ?? (data.context?.quote.currency || absent(t))],
        [t("份额成立日期", "Share-class launch date"), fund.inception ?? absent(t)],
      ]} />
      {Boolean(metrics.longBusinessSummary) && <Disclosure className="mx-details">
        <summary>{t("投资目标", "Investment objective")}</summary>
        <p>{str(metrics.longBusinessSummary)}</p>
      </Disclosure>}
    </Panel>
  );
}

function FundTracking({ fund }: { fund: Fund }) {
  const t = useCopy(), reading = fundReading(fund);
  const when = useEvidenceTime();
  const annual = fund.annualReturns ?? [];
  const familyId = fund.benchmarkRelationship?.relation === "unconfirmed" ? fund.benchmarkRelationship.comparisonId : null;
  const catalogue = useIndexCatalog(Boolean(familyId));
  const family = catalogue.data?.find((index) => index.id === familyId);
  const familyBasis = family && ({
    price: t("价格指数", "Price return"),
    "net-return": t("净回报", "Net return"),
    "total-return": t("总回报", "Total return"),
    "implied-volatility": t("隐含波动率", "Implied volatility"),
  })[family.basis];
  const familyLabel = family
    ? [t(family.nameZh, family.name), family.currency, familyBasis].filter(Boolean).join(" · ")
    : familyId + " · " + t("口径未提供", "Basis unavailable");
  const tracking = trackingDisplay(reading, t, when);
  const trackingLabel = t("一年跟踪差", "1-year tracking difference");
  const hedgeUnconfirmed = fund.benchmarkRelationship?.relation === "unconfirmed"
    || fund.trackingErrorState === "hedged-comparison-unconfirmed"
    || fund.dailyTracking?.state === "hedged-comparison-unconfirmed";
  const reason = trackingReason(reading, t)
    ?? (hedgeUnconfirmed ? t("对冲口径未确认", "Hedged comparison unconfirmed") : null);
  const errorLabel = t("发行商披露的跟踪误差", "Issuer-published tracking error");
  const error = fund.trackingError == null ? absent(t) : percent(fund.trackingError, false, 2);
  return (
    <Panel title={t("指数与跟踪", "Index & tracking")} action={sourceLink(fund.sourceUrl, t("发行商原文", "Issuer source"))}
      help={annual.length > 0 ? <p>{annualBasis(fund)}</p> : undefined}>
      <Facts className="phone-viewport:[&_dd]:min-w-0 phone-viewport:[&_a.mx-text-link]:whitespace-normal" rows={[
        [t("跟踪指数", "Tracked index"), fund.benchmark
          ? <Link className={textLinkClass} href={researchIndexHref(fund.benchmark)}>{fund.indexName}</Link>
          : fund.indexName ?? absent(t)],
        ...(familyId ? [[t("指数家族", "Index family"), <Link key="family" className={textLinkClass}
          href={researchIndexHref({ id: familyId })}>{familyLabel}</Link>] as [string, React.ReactNode]] : []),
        ...(fund.profile?.rebalanceFrequency ? [[t("再平衡频率", "Rebalancing frequency"), fund.profile.rebalanceFrequency] as const] : []).map(([k, v]): [string, string] => [k, v]),
        [trackingLabel, <span key="tracking" className={etfEvidenceClass}>
          <EvidenceReading {...tracking} basisLabel={trackingLabel} />
          {reason && <span className="text-warning">{reason}</span>}
        </span>],
        [errorLabel, <span key="tracking-error" className={etfEvidenceClass}>
          <span>{error}</span>
          <Help label={errorLabel}><p>{fieldEvidence(errorLabel, error, fund.profile?.evidence?.tracking_error, t, when)}</p></Help>
        </span>],
        [t("日度跟踪", "Daily tracking"), fund.dailyTracking?.points.length
          ? sourceLink(fund.dailyTracking.sourceUrl, t("发行商文件", "Issuer file"))
          : hedgeUnconfirmed
            ? t("暂无日度净值与指数历史", "No daily NAV and index history")
            : t("暂无可比的日度净值与指数历史", "No comparable daily NAV and index history")],
        [t("溢折价", "Premium / discount"), fund.premiumDiscount?.points.length
          ? sourceLink(fund.premiumDiscount.sourceUrl, t("发行商资料", "Issuer data")) : absent(t)],
        [t("买卖价差", "Bid–ask spread"), absent(t)],
      ]} />
      <PremiumDiscountSeries data={fund.premiumDiscount} />
      <DailyTrackingSeries data={fund.dailyTracking} hedgeUnconfirmed={hedgeUnconfirmed} />
      {fund.profile?.indexRules && <Disclosure className="mx-details"><summary>{t("指数规则", "Index rules")}</summary><p>{fund.profile.indexRules}</p></Disclosure>}
      {annual.length ? <EvidenceTable
        label={t("年度净值与指数总回报", "Annual NAV and benchmark total returns")}
        rows={annual.toSorted((a, b) => b.year - a.year)}
        columns={[
          { label: t("年度", "Year"), value: (row) => row.year },
          { label: `NAV · ${fund.returnCurrency ?? "—"}`, numeric: true,
            value: (row) => percent(row.navReturn, true, 2) },
          { label: t("指数", "Index"), numeric: true,
            value: (row) => percent(row.benchmarkReturn, true, 2) },
          { label: t("跟踪差 · pp", "Tracking difference · pp"), numeric: true,
            value: (row) => signedPoints(row.trackingDifference * 100) },
        ]}
      /> : <Empty title={t("暂无可比的年度总回报", "No comparable annual total returns")} />}
    </Panel>
  );
}

function annualBasis(fund: Fund) {
  return [fund.issuer, fund.returnBasis, fund.indexName, fund.returnCurrency].filter(Boolean).join(" · ");
}

function underlying(holding: Holding) {
  return !/cash|derivative|collateral|future|forward|swap|option/i.test(holding.assetClass) && holding.weightPct > 0;
}

function FundHoldings({ fund, onExplore }: { fund: Fund; onExplore: (ticker: string) => void }) {
  const t = useCopy(), reading = fundReading(fund);
  const when = useEvidenceTime();
  const snapshot = fund.holdings;
  const all = (snapshot?.holdings ?? []).filter(underlying).sort((a, b) => b.weightPct - a.weightPct);
  const top = all.slice(0, 10);
  const overlap = overlapDisplay(reading, t, when);
  const weight = (n: number) => percent(n / 100, false, 2);
  const totalWeight = (snapshot?.holdings ?? []).reduce((sum, item) => sum + item.weightPct, 0);
  const topWeight = top.reduce((sum, item) => sum + item.weightPct, 0);
  const topBasis = [fund.issuer, t("发行商持仓权重", "Issuer holdings weights"),
    snapshot?.asOf && t("截至 ", "As of ") + when(snapshot.asOf)].filter(Boolean).join(" · ");
  const allocations = [
    { label: t("板块", "Sectors"), values: snapshot?.industryWeights, evidence: snapshot?.evidence?.industry_weights },
    { label: t("国家/地区", "Countries"), values: snapshot?.countryWeights, evidence: snapshot?.evidence?.country_weights },
    { label: t("持仓交易币种", "Holding market currencies"), values: snapshot?.currencyWeights, evidence: snapshot?.evidence?.currency_weights },
  ];
  return (
    <>
      <Panel title={t("持仓与重叠", "Holdings & overlap")} action={sourceLink(fund.sourceUrl, t("发行商原文", "Issuer source"))}
        help={<>{top.length > 0 && <p>{topBasis}</p>}<p>{overlap.description}</p></>}>
        <Facts rows={[
          [t("组合重叠", "Portfolio overlap"), <FundReading key="overlap" {...overlap} />],
          [t("覆盖率 · 基金 / 其余组合", "Coverage · fund / rest"), overlap.fundCoverage + " / " + overlap.restCoverage],
          ...(all.length ? [
            [t("持仓数 / 已披露权重", "Holdings / disclosed weight"), number(all.length, 0) + " / " + weight(totalWeight)],
            [t("前十大集中度", "Top-ten concentration"), weight(topWeight)],
          ] as [string, React.ReactNode][] : []),
        ]} />
        {fund.holdingsState === "holdings-stale" && <Tag tone="warn">{t("持仓未更新", "Holdings stale")}</Tag>}
        {top.length ? <EvidenceTable label={t("前十大持仓", "Top ten holdings")} rows={top} columns={[
          { label: t("名称", "Name"), value: (row) => row.ticker && row.assetClass.toLowerCase().includes("equit")
            ? <Button type="button" variant="link" size="table" className="h-auto px-0 text-start text-[length:inherit] whitespace-normal wrap-anywhere"
                onClick={() => onExplore(row.ticker)}>{row.name || row.ticker}</Button>
            : row.name || row.ticker || row.isin },
          { label: t("权重", "Weight"), numeric: true, value: (row) => weight(row.weightPct) },
          { label: t("板块", "Sector"), value: (row) => row.industry ?? absent(t) },
          { label: t("国家/地区", "Country"), value: (row) => row.country ?? absent(t) },
        ]} /> : <Empty title={fund.holdingsState === "data-failed"
          ? t("持仓数据读取失败", "Holdings data failed")
          : t("暂无持仓披露", "No holdings disclosure")} />}
        {allocations.map(({ label, values, evidence }) => <Disclosure className="mx-details" key={label}>
          <summary>{label}</summary>
          {Object.keys(values ?? {}).length ? <>
            <Help label={label}><p>{fieldEvidence(label, "", evidence, t, when)}</p></Help>
            <Facts rows={Object.entries(values ?? {}).sort((a, b) => b[1] - a[1]).map(([key, n]) => [key, weight(n)])} />
          </> : <p>{absent(t)}</p>}
        </Disclosure>)}
        <Disclosure className="mx-details">
          <summary>{t("重叠明细", "Overlap breakdown")}</summary>
          {fund.matches?.length ? <EvidenceTable label={t("共同持仓的直接及穿透权重", "Direct and look-through weights in shared holdings")}
            rows={fund.matches}
            columns={[
              { label: t("名称", "Name"), value: (row) => row.name },
              { label: t("基金", "Fund"), numeric: true, value: (row) => percent(row.fundWeight, false, 2) },
              { label: t("直接持有", "Direct"), numeric: true, value: (row) => row.restDirectWeight > 0 ? percent(row.restDirectWeight, false, 2) : "—" },
              { label: t("经其他基金", "Via other funds"), value: (row) => Object.keys(row.restViaFund).length
                ? <ul className="m-0 list-none p-0">{Object.entries(row.restViaFund).map(([isin, value]) => <li key={isin}>{isin} · {percent(value, false, 2)}</li>)}</ul> : "—" },
            ]}
          /> : <p>{reading.overlap.value === 0 ? t("没有已识别的共同持仓", "No identified holdings in common") : absent(t)}</p>}
        </Disclosure>
      </Panel>
    </>
  );
}

function USFundPeers({ peers }: { peers: USFundPeer[] }) {
  const t = useCopy();
  const { locale } = useLocale();
  return <Panel className="mx-us-fund-peers [&_.mx-table_:is(th,td)]:whitespace-normal [&_.mx-table_td:nth-child(2)_.mx-text-link]:wrap-anywhere [&_.mx-table_td:nth-child(2)_.mx-text-link]:whitespace-normal [&_.mx-table_td:last-child>.mx-etf-evidence]:flex-nowrap [&_.mx-table_td:last-child>.mx-etf-evidence]:whitespace-nowrap" title={t("美国同类", "US peers")}>
    <EvidenceTable label={t("美国同类 ETF", "US peer ETFs")} rows={peers} columns={[
      { label: "ETF", value: (row) => <Link
        className={textLinkClass}
        href={`/research?ticker=${encodeURIComponent(row.fund.ticker)}`}
        aria-label={row.fund.ticker + " · " + row.fund.name}
      >{row.fund.ticker}</Link> },
      { label: t("跟踪指数", "Tracked index"), value: (row) => sourceLink(row.fund.sourceUrl, row.fund.benchmark) },
      { label: t("关系", "Relationship"), value: (row) => <span className={etfEvidenceClass}>
        {usFundRelation(row, t)}
        <Help label={t("查看关系依据", "View relationship evidence")}>
          <p>{locale === "zh" ? row.differenceZh : row.differenceEn}</p>
          <p>{sourceLink(row.localSourceUrl, row.localBenchmark)}</p>
          <p>{t("核实日期", "Verified")} · <time className="mx-mono" dateTime={row.verifiedOn}>{row.verifiedOn}</time></p>
        </Help>
      </span> },
    ]} />
  </Panel>;
}

function FundPeers({ data, separate }: { data: ResearchLensSnapshot; separate: boolean }) {
  const t = useCopy();
  const when = useEvidenceTime();
  const query = useQuery(fundQuery(data.ticker, data.runId, "peers"));
  const comparison = query.data?.peerComparison;
  // Public peers responses carry identity only. The profile is the issuer-evidence source.
  const evidenceProfile = useQuery({
    ...fundQuery(data.ticker, data.runId, "profile"),
    enabled: Boolean(query.isSuccess && !comparison && !query.data?.sourceUrl),
  });
  const title = separate ? t("UCITS 同类", "UCITS peers") : t("同类", "Peers");
  const status = <QueryReadStatus key={data.ticker} label={title} failed={query.isError}
    ready={!!comparison && !query.isError} error={query.error} />;
  if (query.isPending) return <>{status}<Pending /></>;
  if (query.isError) return <>{status}<QueryError retry={query.refetch} /></>;
  if (!comparison) return <>{status}<Panel title={title}>
    <Empty title={t("暂无已核实的同类份额", "No verified peers available")}
      action={sourceLink(query.data?.sourceUrl ?? evidenceProfile.data?.sourceUrl, t("发行商原文", "Issuer source"))} />
  </Panel></>;
  const fee = t("费率", "Fee");
  const size = t("份额类别资产", "Share-class assets");
  const tracking = t("一年跟踪差", "1-year tracking difference");
  const overlap = t("组合重叠", "Portfolio overlap");
  const metrics = { fee, shareClassSize: size, tracking, overlap };
  return <>{status}<Panel title={title} help={
    <>
      <p>{[comparison.benchmark, comparison.domicile, hedge(comparison.hedging, t), income(comparison.incomeUse, t)].join(" · ")}</p>
      <p>{t("分位按数值从低到高排列，并列取中间位置。每项只与有同口径读数的份额比较。", "Percentiles rank values from low to high, with ties at the midpoint. Each metric uses only share classes with comparable readings.")}</p>
      <p>{t("快照时间", "Snapshot time")} · {when(comparison.publishedAt)}</p>
      <dl className="my-[1em] wrap-anywhere">{comparison.funds.map((row) => (
        <div key={row.isin} className="my-3">
          <dt className="font-semibold">{row.name}</dt>
          {row.fee && <dd className="m-0">{fieldEvidence(row.fee.basis, percent(row.fee.value, false, 2), row.fee.evidence, t, when)}</dd>}
          {row.shareClassSize && <dd className="m-0">{fieldEvidence(size, currency(row.shareClassSize.value, row.shareClassSize.basis, 0), row.shareClassSize.evidence, t, when)}</dd>}
          {row.tracking && <dd className="m-0">{trackingDisplay({ tracking: row.tracking, indexName: comparison.benchmark }, t, when).description}</dd>}
          {row.overlap && <dd className="m-0">{overlapDisplay({ overlap: row.overlap, evidence: row.overlapEvidence ? { holdings_date: row.overlapEvidence } : undefined }, t, when).description}</dd>}
        </div>
      ))}</dl>
    </>
  }>
    <EvidenceTable label={t("同类 ETF 对比", "Compare peer ETFs")} rows={comparison.funds} columns={[
      { label: "ETF", value: (row) => row.heldTicker
        ? <Link className={textLinkClass} href={`/research?ticker=${encodeURIComponent(row.heldTicker)}&view=peers`} aria-label={row.heldTicker + " · " + row.name}>{row.heldTicker}</Link>
        : sourceLink(row.sourceUrl, row.name) ?? row.name },
      { label: fee, numeric: true, value: (row) => row.fee
        ? percent(row.fee.value, false, 2)
        : "—" },
      { label: size, numeric: true, value: (row) => row.shareClassSize
        ? currency(row.shareClassSize.value, row.shareClassSize.basis, 0)
        : "—" },
      { label: tracking, numeric: true, value: (row) => row.tracking
        ? <FundReading {...trackingDisplay({ tracking: row.tracking, indexName: comparison.benchmark }, t, when)} />
        : "—" },
      { label: overlap, numeric: true, value: (row) => row.overlap
        ? <FundReading {...overlapDisplay({ overlap: row.overlap }, t, when)} />
        : "—" },
    ]} />
    <Disclosure className="mx-details">
      <summary>{t("本基金分位", "This fund’s percentiles")}</summary>
      <Facts rows={Object.entries(metrics).map(([key, label]) => {
        const rank = comparison.ranks?.[key];
        const title = rank && [
          t("可比份额", "Comparable share classes") + ": " + rank.comparableIsins.join(", "),
          t("快照时间", "Snapshot time") + ": " + when(comparison.publishedAt),
        ].join(" · ");
        return [label, rank
          ? <span key={key} className="inline-flex flex-wrap items-baseline gap-x-2">
            <span className={etfEvidenceClass}>
              {"P" + number(rank.percentile, 0)}
              <small>· {rank.count}{rank.count === 1 ? t(" 只", " fund") : t(" 只", " funds")}</small>
            </span>
            {title && <Help label={label}><p className="wrap-anywhere">{title}</p></Help>}
          </span>
          : "—"];
      })} />
    </Disclosure>
  </Panel></>;
}

export function FundJournal({ data }: { data: ResearchLensSnapshot }) {
  const t = useCopy();
  const when = useEvidenceTime();
  const fund = useQuery(fundQuery(data.ticker, data.runId, "journal"));
  const prices = useQuery(researchPriceQuery(data.ticker, data.runId, "1d"));
  const marks = (prices.data?.tradeMarkers ?? []).toSorted((a, b) => b.date.localeCompare(a.date));
  const disclosures = (fund.data?.disclosures ?? []).toSorted((a, b) => b.observedAt.localeCompare(a.observedAt));
  return <>
    <Panel title={t("交易记录", "Trade records")}>
      <QueryReadStatus failed={prices.isError} ready={!!prices.data && !prices.isError} error={prices.error} />
      {prices.isPending ? <Pending /> : prices.isError ? <QueryError retry={prices.refetch} /> : marks.length ? <EvidenceTable
        label={t("交易记录", "Trade records")} rows={marks}
        columns={[
          { label: t("交易日", "Trade date"), value: (row) => <time dateTime={row.date} title={t("券商交易流水", "Broker transaction ledger")}>{when(row.date)}</time> },
          { label: t("标记", "Mark"), value: (row) => row.kind },
          { label: t("账户", "Accounts"), value: (row) => row.accounts.map((a) => a === "isa" ? "ISA" : "Invest").join(" / ") },
        ]}
      /> : <Empty title={t("暂无交易记录", "No trade records")} />}
    </Panel>
    <Panel title={t("指数变动与持仓披露", "Index changes & holdings disclosures")}>
      <QueryReadStatus failed={fund.isError} ready={!!fund.data && !fund.isError} error={fund.error} />
      {fund.isPending ? <Pending /> : fund.isError ? <QueryError retry={fund.refetch} /> : disclosures.length ? <EvidenceTable
        label={t("发行商披露", "Issuer disclosures")} rows={disclosures} columns={[
          { label: t("日期", "Date"), value: (row) => <time dateTime={row.effectiveAt ?? row.observedAt.slice(0, 10)}
            title={t("观察于 ", "Observed ") + when(row.observedAt)}>{when(row.effectiveAt ?? row.observedAt.slice(0, 10))}</time> },
          { label: t("事项", "Event"), value: (row) => row.kind === "holdings"
            ? sourceLink(row.sourceUrl, t("持仓披露", "Holdings disclosure")) ?? t("持仓披露", "Holdings disclosure")
            : <span className={etfEvidenceClass}>
              {`${row.previousValue ?? "—"} → ${row.value}`}
              <Help label={t("基准变更记录", "Observed benchmark change")}>
                <p>{t("观察于", "Observed")} {when(row.observedAt)}</p>
                <p>{t("生效日期", "Effective date")} · {row.effectiveAt ? when(row.effectiveAt) : absent(t)}</p>
                {row.evidence?.fetchedAt && <p>{t("读取于", "Fetched")} {when(row.evidence.fetchedAt)}</p>}
                <p>{sourceLink(row.sourceUrl, t("当前发行商来源", "Current issuer source"))}</p>
                <p>{sourceLink(row.previousEvidence?.sourceUrl, t("先前发行商来源", "Previous issuer source"))}</p>
              </Help>
            </span> },
        ]}
      /> : <Empty title={t("暂无已记录的发行商披露", "No recorded issuer disclosures")} />}
    </Panel>
  </>;
}
