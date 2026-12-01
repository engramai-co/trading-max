"use client";

import { Disclosure } from "@/components/ui/disclosure";
import { financialTableClass, researchSourceListClass, researchUnitClass } from "./research-styles";
import { Table, TableHeader, TableBody, TableFooter, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { useCallback, useLayoutEffect, useRef } from "react";
import type { ResearchLensSnapshot } from "@/lib/types";
import { quoteUnit, quoteValue } from "./financial-values";
import { useLocale } from "@/components/locale-provider";
import { formatCalendarDate } from "@/ui/formatters";
import { compact, number, object, objects, percent, str } from "@/workspace/data";
import { numeric } from "@/lib/numeric";
import { cn } from "@/lib/utils";
import { Facts, Panel, useCopy } from "./foundation";
import type { Preview } from "./research-facts";
import { evidenceGroups, metricNames } from "./research-facts";
import { SelectPicker } from "./picker";
import { contextFactsClass, valuationSummaryClass } from "./valuation-styles";

const keys = ["bear", "base", "bull"] as const;
const sensitivityHeading = "px-mx-sm py-[12px] font-medium whitespace-nowrap";
const evidenceInputValue = "m-0 text-end tabular-nums";

/** Growth × cost-of-equity grid around the base scenario. */
export function ValuationSensitivity({ result }: { result: Preview }) {
  const t = useCopy();
  const residual = result.basis.family === "residual-income";
  const container = useRef<HTMLDivElement>(null);
  const setContainer = useCallback((element: HTMLDivElement | null) => { container.current = element; }, []);
  useLayoutEffect(() => {
    const scrollport = container.current;
    const base = scrollport?.querySelector<HTMLTableCellElement>("[data-base]");
    const rowHeader = base?.parentElement?.querySelector("th");
    if (!scrollport || !base || !rowHeader) return;

    let lastInitialPosition = scrollport.scrollLeft;
    const revealBase = () => {
      // Only position this table. Moving the page or focus would interrupt reading.
      if (Math.abs(scrollport.scrollLeft - lastInitialPosition) > 1) return;
      const viewport = scrollport.getBoundingClientRect();
      const left = rowHeader.getBoundingClientRect().right;
      const right = viewport.left + scrollport.clientWidth;
      const cell = base.getBoundingClientRect();
      if (cell.right <= right && cell.left >= left) return;
      const precedingCell = base.previousElementSibling;
      const bothFit = precedingCell && cell.right - precedingCell.getBoundingClientRect().left <= right - left;
      const delta = bothFit ? cell.right - right : cell.left - left - 2;
      scrollport.scrollLeft += delta;
      lastInitialPosition = scrollport.scrollLeft;
    };
    revealBase();
    const resize = new ResizeObserver(revealBase);
    resize.observe(scrollport);
    resize.observe(base);
    return () => resize.disconnect();
  }, []);

  return (
      <Panel
        title={residual ? t("ROE × 股权成本","ROE × cost of equity") : t("增长 × 折现率", "Growth × cost of equity")}
        action={
          <span className={researchUnitClass}>
            {t("中性情景", "Base scenario")} · {result.horizon}
            {t(" 年", " years")} · {quoteUnit(result.basis.currency).currency}
          </span>
        }
      >
        <Table
          label={t("二维敏感性矩阵", "Two-dimensional sensitivity matrix")}
          className="mx-sensitivity-matrix w-full [border-spacing:0_5px] text-[12px]"
          containerProps={{
            // The sticky row headings need the table's intrinsic width in WebKit.
            // Keep the shared print rule in control of the scroll cue's content.
            className: "mx-table-scroll mx-sensitivity-scroll grid-cols-[minmax(max-content,1fr)] " +
              "[@media_screen]:after:start-auto [@media_screen]:after:end-0",
            ref: setContainer,
            onKeyDown: (event) => {
              const scrollport = event.currentTarget;
              if (event.target !== scrollport || event.altKey || event.metaKey || event.ctrlKey || event.shiftKey ||
                  scrollport.scrollWidth <= scrollport.clientWidth) return;
              if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
                // WebKit on touch viewports does not pan a focused scroll region with arrow keys.
                event.preventDefault();
                scrollport.scrollLeft += event.key === "ArrowLeft" ? -48 : 48;
              }
            },
          }}
        >
          <TableHeader>
            <TableRow>
              <TableHead scope="col" className={sensitivityHeading}>{residual ? t("折现率 / ROE","Discount / ROE") : t("折现率 / 增长", "Discount / growth")}</TableHead>
              {result.sensitivity.slice(0, 5).map((cell, i) => (
                <TableHead scope="col" key={i} className={`${sensitivityHeading} text-end`}>{percent(cell.growth)}</TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {[0, 1, 2, 3, 4].map((row) => (
              <TableRow key={row}>
                <TableHead scope="row" className={sensitivityHeading}>{percent(result.sensitivity[row * 5].discountRate)}</TableHead>
                {result.sensitivity
                  .slice(row * 5, row * 5 + 5)
                  .map((cell, col) => (
                    <TableCell
                      key={col}
                      data-base={(row === 2 && col === 2) || undefined}
                      className="tm-heat-subtle min-w-[105px] rounded-(--radius-heat-tile) border-x-[2.5px] border-x-card
                        bg-clip-padding px-[12px] py-[15px] text-end align-top whitespace-nowrap
                        data-[tone=up]:text-gain data-[tone=down]:text-loss data-base:outline-solid data-base:outline-2 data-base:outline-offset-[-2px]
                        data-base:outline-link forced-colors:data-base:outline-[Highlight]"
                      data-tone={cell.upside >= 0 ? "up" : "down"}
                    >
                      <strong className="mb-[4px] block text-[16px]">{quoteValue(cell.value, result.basis.currency, { style: "figure" })}</strong>
                      <span>{percent(cell.upside, true, 1)}</span>
                      {row === 2 && col === 2 && <span className="mx-sensitivity-base block text-foreground">{t("基准假设", "Base assumptions")}</span>}
                    </TableCell>
                  ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Panel>
  );
}

/** Year-by-year projection of one scenario, with its inputs and sources. */
export function ValuationWorksheet({
  result,
  projection,
  worksheet,
  onWorksheet,
  scenarioNames,
}: {
  result: Preview;
  projection: Preview["scenarios"][string];
  worksheet: string;
  onWorksheet: (scenario: string) => void;
  scenarioNames: Record<string, string>;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const residual = result.basis.family === "residual-income";
  const earnings = result.basis.family === "net-income";
  const financed = projection.years.some(year => year.financing != null);
  const totalsLabelColumns = residual ? 4 : financed ? 7 : 6;
  const price = (value: number | null | undefined) => quoteValue(value, result.basis.currency);
  const totals = [
    {
      label: residual ? t("期初净资产 + 剩余收益现值", "Opening book + PV of residual earnings")
        : earnings ? t("净利润现值", "Present value of earnings") : t("预测现金流现值", "Projected cash-flow present value"),
      value: price(projection.operatingValue),
    },
    {
      label: residual ? t("期末溢价现值", "Discounted terminal premium")
        : t("终值现值", "Terminal present value") + " · " + percent(projection.terminalContribution),
      value: price(residual ? projection.terminalPremiumPresentValue : projection.terminalPresentValue),
    },
    { label: t("每股价值", "Value per share"), value: price(projection.value) },
    ...(residual ? [{
      label: t("期末卖出价现值占每股价值", "Discounted exit price / value"), value: percent(projection.terminalContribution),
    }] : []),
    ...(projection.equityFloorAdjustment > 0 ? [{
      label: t("股权零下限调整", "Equity zero-floor adjustment"), value: price(projection.equityFloorAdjustment),
    }] : []),
  ];
  return (
      <Panel
        title={t("年度计算底稿", "Annual projection")}
        action={
          <div className="flex min-w-0 flex-wrap items-center gap-2 max-md:grid">
            <span className={researchUnitClass} aria-hidden="true">{t("底稿情景", "Worksheet scenario")}</span>
            <SelectPicker
              aria-label={t("底稿情景", "Worksheet scenario")}
              value={worksheet}
              onChange={(v) => onWorksheet(v ?? "base")}
              options={keys.map((k) => ({ value: k, label: scenarioNames[k] }))}
            />
          </div>
        }
      >
        <Table containerProps={{ className: "mx-table-scroll" }} label={t("现金流预测明细", "Cash-flow projection details")} className={financialTableClass} pinFooter>
          <TableHeader>
            <TableRow>
              <TableHead scope="col">{t("年份", "Year")}</TableHead>
              {residual ? (
                <>
                  <TableHead scope="col">ROE</TableHead>
                  <TableHead scope="col">{t("期末每股净资产", "Closing book / share")}</TableHead>
                  <TableHead scope="col">{t("每股盈利", "Earnings / share")}</TableHead>
                  <TableHead scope="col">{t("每股剩余收益", "Residual income / share")}</TableHead>
                </>
              ) : (
                <>
                  <TableHead scope="col">{t("增长", "Growth")}</TableHead>
                  <TableHead scope="col">{t("营收", "Revenue")}</TableHead>
                  <TableHead scope="col">{earnings ? t("净利率", "Net margin") : t("现金流率", "FCF margin")}</TableHead>
                  <TableHead scope="col">{earnings ? t("净利润", "Net income") : t("现金流", "Cash flow")}</TableHead>
                  {financed && <TableHead scope="col">{t("股权融资", "Equity issued")}</TableHead>}
                  <TableHead scope="col">{t("股数", "Shares")}</TableHead>
                  <TableHead scope="col">{earnings ? t("每股盈利", "Earnings / share") : t("每股净流量", "Net flow / share")}</TableHead>
                </>
              )}
              <TableHead scope="col">{t("折现后每股值", "PV / share")}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {projection.years.map((y) => (
              <TableRow key={y.year}>
                <TableHead scope="row">{y.year}</TableHead>
                {residual ? (
                  <>
                    <TableCell>{percent(y.roe)}</TableCell>
                    <TableCell>{quoteValue(y.closingBook, result.basis.currency)}</TableCell>
                    <TableCell>{quoteValue(y.earningsPerShare, result.basis.currency)}</TableCell>
                  </>
                ) : (
                  <>
                    <TableCell>{percent(y.growth)}</TableCell>
                    <TableCell>{quoteValue(y.revenue, result.basis.currency, { style: "compact", locale })}</TableCell>
                    <TableCell>{percent(y.fcfMargin)}</TableCell>
                    <TableCell>{quoteValue(y.freeCashflow, result.basis.currency, { style: "compact", locale })}</TableCell>
                    {financed && <TableCell>{quoteValue(y.financing ?? 0, result.basis.currency, { style: "compact", locale })}</TableCell>}
                    <TableCell>{compact(y.shares, locale)}</TableCell>
                  </>
                )}
                <TableCell>{quoteValue(y.cashflowPerShare, result.basis.currency)}</TableCell>
                <TableCell>{quoteValue(y.presentValue, result.basis.currency)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
          <TableFooter className="mx-worksheet-wide-totals phone-viewport:[@media_screen]:hidden">
            {totals.map(({ label, value }) => <TableRow key={label}>
              <TableHead scope="row" colSpan={totalsLabelColumns}>
                {/* Keep the spanning label from widening the year column. */}
                <span className="mx-worksheet-total-label block [inline-size:max-content] [max-inline-size:var(--tm-table-footer-label-width,100%)]
                  whitespace-normal wrap-break-word [@media_screen]:[translate:var(--tm-table-inline-shift,0px)]">{label}</span>
              </TableHead>
              <TableCell colSpan={2}>{value}</TableCell>
            </TableRow>)}
          </TableFooter>
        </Table>
        <Table containerProps={{ className: "mx-worksheet-compact-totals hidden phone-viewport:[@media_screen]:grid " +
          "phone-viewport:[@media_screen]:mbs-[8px] phone-viewport:[@media_screen]:[border-block-start:1px_solid_var(--border)]" }}
          label={t("底稿合计", "Worksheet totals")} className={cn(financialTableClass, "border-current")} pinFirst={false}>
          <TableBody>
            {totals.map(({ label, value }) => <TableRow key={label}>
              <TableHead scope="row" className="not-phone-viewport:font-semibold phone-viewport:[@media_screen]:whitespace-normal
                phone-viewport:[@media_screen]:wrap-anywhere">{label}</TableHead>
              <TableCell className="text-end not-phone-viewport:font-semibold">{value}</TableCell>
            </TableRow>)}
          </TableBody>
        </Table>
        <Disclosure variant="chart-data" className="mx-valuation-disclosure">
          <summary className={valuationSummaryClass}>{t("输入与来源", "Inputs & sources")}</summary>
          <dl className="mx-evidence-inputs my-[1em] grid grid-cols-[1fr_1fr] gap-[12px] text-[13px]">
            {residual ? <>
              <dt>{t("普通股净利润", "Common earnings")}</dt>
              <dd className={evidenceInputValue}>{quoteValue(result.basis.commonEarnings, result.basis.currency, { digits: 0 })}</dd>
              <dt>{t("每股净资产", "Book value per share")}</dt>
              <dd className={evidenceInputValue}>{quoteValue(result.basis.bookPerShare, result.basis.currency)}</dd>
            </> : <>
            <dt>{t("起始营收", "Starting revenue")}</dt>
            <dd className={evidenceInputValue}>{quoteValue(result.basis.revenue, result.basis.currency, { digits: 0 })}</dd>
            <dt>
              {earnings
                ? t("起始净利率", "Starting net margin")
                : t("起始现金流率", "Starting FCF margin")}
            </dt>
            <dd className={evidenceInputValue}>{percent(result.basis.startMargin, false, 2)}</dd>
            </>}
            <dt>{t("总股数", "Shares outstanding")}</dt>
            <dd className={evidenceInputValue}>{number(result.basis.shares, 0)}</dd>
          </dl>
          <ul className={cn(researchSourceListClass, "my-[1em]")}>
            {(result.references ?? []).map((reference, i) => (
              <li key={`reference-${i}`}>
                <strong>
                  {scenarioNames[reference.scenario]} ·{" "}
                  {reference.source === "historical-revenue-cagr"
                    ? t("历史营收 CAGR", "Historical revenue CAGR")
                    : t("营收共识参考", "Revenue consensus reference")}
                </strong>
                <span>
                  {reference.period} · {percent(reference.referenceValue ?? reference.value, false, 2)}
                  {!!reference.adjustment &&
                    ` · ${t("情景调整", "Scenario adjustment")} ${number(reference.adjustment * 100, 2)} pp`}
                </span>
                {(reference.evidence ?? []).map((e, j) =>
                  e.url ? (
                    <a
                      key={j}
                      href={e.url}
                      rel="noreferrer"
                      target="_blank"
                      aria-label={`${t("营收共识参考", "Revenue consensus reference")} · ${e.publishedAt ?? t("原始披露", "original filing")}`}
                    >
                      {e.publishedAt
                        ? formatCalendarDate(e.publishedAt, locale)
                        : t("原始披露", "Original filing")}{" "}
                      ↗
                    </a>
                  ) : null,
                )}
              </li>
            ))}
            {evidenceGroups(result.basis.evidence ?? []).map((g) => (
              <li key={g.metric}>
                <strong>{metricNames[g.metric] ? t(...metricNames[g.metric]) : g.metric}</strong>
                {g.source && <span>{g.source}</span>}
                {g.links.map((l) => (
                  <a
                    key={l.url}
                    href={l.url}
                    rel="noreferrer"
                    target="_blank"
                    aria-label={`${metricNames[g.metric] ? t(...metricNames[g.metric]) : g.metric} · ${l.date ?? t("原始披露", "original filing")}`}
                  >
                    {l.date ? formatCalendarDate(l.date, locale) : t("原始披露", "Original filing")} ↗
                  </a>
                ))}
              </li>
            ))}
          </ul>
        </Disclosure>
      </Panel>
  );
}

export function GrowthContext({
  data,
  analyst,
}: {
  data: ResearchLensSnapshot;
  analyst: Record<string, unknown>;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const facts = data.financialFacts;
  const annual = (facts?.periods ?? [])
    .filter((p) => p.kind === "annual")
    .map((p) => ({
      date: p.providerEnd,
      value: facts?.observations.find(
        (o) => o.periodId === p.id && o.metric === "revenue",
      )?.value,
    }))
    .toSorted((a, b) => a.date.localeCompare(b.date));
  const filed = objects(object(data.researchEvidence).annualRevenue)
    .filter((o) => o.currency === facts?.currency)
    .map((o) => ({ date: str(o.periodEnd), value: numeric(o.value) }))
    .toSorted((a, b) => a.date.localeCompare(b.date));
  const cagr = (years: number) => {
    for (const series of [annual, filed]) {
      const last = series.at(-1);
      if (!last?.value || last.value <= 0) continue;
      const first = series.find(
        (o) =>
          o.value != null &&
          o.value > 0 &&
          Math.abs(
            (Date.parse(last.date) - Date.parse(o.date)) / 86400000 / 365.25 -
              years,
          ) < 0.08,
      );
      if (first?.value)
        return percent(
          (last.value / first.value) **
            ((365.25 * 86400000) /
              (Date.parse(last.date) - Date.parse(first.date))) -
            1,
          true,
          2,
        );
    }
    return "—";
  };
  const quarter = facts?.periods
    .filter((p) => p.kind === "quarterly")
    .toSorted((a, b) => b.providerEnd.localeCompare(a.providerEnd))[0];
  const yoy = facts?.observations.find(
    (o) => o.periodId === quarter?.id && o.metric === "revenueGrowth",
  )?.value;
  const next = objects(analyst.revenueEstimate).find(
    (r) => str(r.period ?? r.index) === "+1y",
  );
  // Name the fiscal year the consensus covers instead of appending its end date.
  const nextYear = str(next?.endDate).slice(0, 4);
  return (
    <Panel
      className="mx-growth-context"
      title={t("营收增长参考", "Revenue-growth reference")}
      help={t(
        "历史 CAGR 按所示年度收入跨度复算；最新季度同比与下一财年共识各用自己的期间。它们是参考，修改模型仍由你决定。",
        "Historical CAGR uses the available annual-revenue span. Latest-quarter YoY and next-fiscal-year consensus retain their own periods. These references do not overwrite your model inputs.",
      )}
    >
      <Facts
        className={contextFactsClass}
        rows={[
          [t("历史 3 年 CAGR", "Historical 3Y CAGR"), cagr(3)],
          [t("历史 5 年 CAGR", "Historical 5Y CAGR"), cagr(5)],
          [
            quarter
              ? `${quarter.label} ${t("同比", "YoY")}`
              : t("最新季度同比", "Latest-quarter YoY"),
            percent(yoy, true, 2),
          ],
          [
            nextYear
              ? locale === "zh" ? `${nextYear} 财年营收共识` : `FY${nextYear} revenue consensus`
              : t("下一财年营收共识", "Next fiscal-year revenue consensus"),
            percent(next?.growth, true, 2),
          ],
        ]}
      />
    </Panel>
  );
}
