"use client";
import { metricGridClass, textLinkClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import type { ResearchLensSnapshot, ResearchShell } from "@/lib/types";
import { useLocale } from "@/components/locale-provider";
import { formatCalendarDate } from "@/ui/formatters";
import { ArrowRight, ArrowUpRight } from "lucide-react";
import { useId, useState } from "react";
import { compact, currency, object, objects, percent, safeUrl, str } from "@/workspace/data";
import { nextEarningsDate } from "./analyst-data";
import { useAssistant } from "./assistant/context";
import { PageInspection } from "./assistant/inspection-entry";
import { industryName } from "./exposure-names";
import { Bento, Facts, Metric, Panel, useCopy } from "./foundation";
import Link from "./link";
import { factIndex, metricNames } from "./research-facts";
import { documentFeedClass, rankingLinkClass } from "./research-styles";
import { filingTitle } from "./research-filings";
import { useRouteState } from "./route-state";

/** First two period-delimited sentences of a business description for the collapsed overview card. */
export function businessExcerpt(summary: string): string {
  const breakAt = /\.\s+(?=[A-Z])/g;
  const first = breakAt.exec(summary);
  if (!first) return summary;
  const second = breakAt.exec(summary);
  const secondEnd = second ? second.index + 1 : summary.length;
  return `${summary.slice(0, first.index + 1)} ${summary.slice(first.index + first[0].length, secondEnd)}`;
}

/** A panel title that opens the lens holding its detail. */
function LensTitle({ label, onOpen }: { label: string; onOpen: () => void }) {
  return (
    <Button variant="ghost"
      className="mx-overview-title-action mx-[-12px] my-[min(0px,calc((1lh-var(--mx-action-size))/2))] justify-start text-balance gap-1 border-0 px-3 text-start text-[length:inherit] font-[number:inherit] leading-[inherit] whitespace-normal"
      onClick={onOpen}>
      {label}
      <ArrowRight size={16} aria-hidden="true" />
    </Button>
  );
}

export function CompanyOverview({
  data,
  context,
  gics,
  financialsAvailable,
}: {
  data: ResearchLensSnapshot;
  context?: ResearchLensSnapshot;
  gics?: ResearchShell["instruments"][number]["gics"];
  financialsAvailable: boolean;
}) {
  const t = useCopy(),
    { params, update } = useRouteState("push");
  const { locale } = useLocale();
  const { ready } = useAssistant();
  const [expanded, setExpanded] = useState(false);
  const [summaryOpen, setSummaryOpen] = useState(false);
  const descriptionId = useId();
  const facts = context?.financialFacts ?? data.financialFacts;
  const get = facts ? factIndex(facts) : () => undefined;
  const keys = ["revenue", "operatingMargin", "netIncome", "freeCashflow"];
  const period = facts?.periods?.filter((p) => keys.some((key) => get(p.id, key)?.value != null))
    .sort((a, b) => b.providerEnd.localeCompare(a.providerEnd)
      || Number(b.kind === "ttm") - Number(a.kind === "ttm")
      || Number(b.kind === "annual") - Number(a.kind === "annual"))[0];
  const financials = new URLSearchParams(params.toString());
  financials.set("view", "fundamentals");
  const info = object(object(context?.fundamentals ?? data.fundamentals).metrics),
    impact = data.portfolioImpact;
  const evidence = object(context?.researchEvidence ?? data.researchEvidence),
    filings = objects(evidence.filings)
      .filter((f) => safeUrl(str(f.url)))
      .slice(0, 3);
  const date = nextEarningsDate(data, new Date());
  const profile = object(context?.fundamentals ?? data.fundamentals);
  // GICS from the security master is the classification look-through uses too.
  const classification = (
    gics?.sectorName ? [gics.sectorName, gics.industryName] : [profile.sector, profile.industry]
  )
    .map(str)
    .filter(Boolean)
    .map((name) => industryName(name, locale));
  const summary = str(info.longBusinessSummary);
  const excerpt = businessExcerpt(summary);
  const expandable = excerpt.length < summary.length;
  // With MaxAI on, the provider's English description can be restated in Chinese.
  const offerSummary = ready && locale === "zh" && Boolean(summary) && Boolean(data.runId);
  return (
    <Bento className="mx-overview-bento">
      <Panel
        bare
        className="mx-bento-wide"
        title={t("经营要点", "Operating facts")}
        action={period ? (
          <span>{period.label} · {facts?.currency ?? "—"}</span>
        ) : (
          <div className="flex flex-wrap items-center gap-x-3">
            <span className="text-sm text-muted-foreground">{t("暂无经营要点", "Operating facts unavailable")}</span>
            {financialsAvailable && (
              <a className={textLinkClass + " min-h-[var(--mx-action-size)]"} href={"?" + financials}>
                {t("查看财报", "View financials")}
              </a>
            )}
          </div>
        )}
      >
        {period && (
          <div className={metricGridClass + " mx-overview-facts grid-cols-4 gap-y-7 phone-viewport:grid-cols-2 phone-viewport:gap-y-[var(--mx-space-items)]"}>
            {keys.flatMap((key) => {
              const value = get(period.id, key);
              if (value?.value == null) return [];
              return (
                <Button
                  variant="ghost"
                  className="mx-fact-button [&_.mx-number]:overflow-x-auto [&_.mx-number]:whitespace-nowrap block min-w-0 border-0 p-0 text-start font-normal leading-[inherit] whitespace-normal"
                  key={key}
                  onClick={() => update({
                    view: "fundamentals",
                    frequency: period.kind,
                    period: period.id,
                    financialMode: "performance",
                    metricGroup: key === "freeCashflow" ? "cashflow" : key === "operatingMargin" ? "margins" : "income",
                    fact: key,
                  })}
                >
                  <Metric
                    label={t(...metricNames[key])}
                    value={value.unit === "ratio"
                      ? percent(value.value, key.endsWith("Growth"))
                      : compact(value.value, locale)}
                  />
                </Button>
              );
            })}
          </div>
        )}
      </Panel>
      <Panel
        bare
        title={
          <LensTitle
            label={t("业务", "Business")}
            onOpen={() =>
              update({ view: "fundamentals", financialMode: "business", frequency: "annual" })
            }
          />
        }
        action={
          safeUrl(str(info.website)) ? (
            <a
              className={textLinkClass}
              href={safeUrl(str(info.website))}
              target="_blank"
              rel="noreferrer"
            >
              {t("公司网站", "Company website")} <ArrowUpRight size={14} className="inline" aria-hidden="true" />
            </a>
          ) : undefined
        }
      >
        <p className="mx-company-sector mb-3 text-[14px] leading-[1.7] font-medium">
          {classification.join(" / ")}
        </p>
        {summary && (
          <p
            id={descriptionId}
            className={cn("my-3.5 leading-[1.7] wrap-anywhere phone-viewport:text-(length:--mx-text-body) phone-viewport:font-normal phone-viewport:leading-[1.5]", expandable && !expanded ? "mx-business-excerpt line-clamp-4" : "mx-business-description text-pretty")}
            lang="en"
          >
            {expandable && !expanded ? excerpt + " …" : summary}
          </p>
        )}
        {(expandable || offerSummary) && (
          <div className="mx-company-description-actions -ms-mx-md flex flex-wrap items-center">
            {expandable && (
              <Button variant="ghost" className="h-auto whitespace-normal"
                aria-expanded={expanded} aria-controls={descriptionId}
                onClick={() => setExpanded((open) => !open)}>
                {expanded ? t("收起公司简介", "Show less") : t("展开公司简介", "Read full description")}
              </Button>
            )}
            {offerSummary && (
              <Button variant="link" className="mx-summary-trigger" aria-expanded={summaryOpen}
                onClick={() => setSummaryOpen((open) => !open)}>
                ✦ {t("中文摘要", "Chinese summary")}
              </Button>
            )}
          </div>
        )}
        {offerSummary && summaryOpen && (
          <PageInspection
            role="company-summary"
            object={data.ticker}
            context={{ ticker: data.ticker }}
            snapshotId={data.runId}
            search={new URLSearchParams({ ticker: data.ticker, view: "overview", scope: "broker_total" }).toString()}
            register={false}
            onClose={() => setSummaryOpen(false)}
          />
        )}
      </Panel>
      <Panel
        bare
        title={
          <LensTitle
            label={t("近期披露与预期", "Disclosures & expectations")}
            onOpen={() => update({ view: "analyst", analystView: "forecast" })}
          />
        }
      >
        {date && (
          <Button variant="ghost"
            className="flex w-full justify-between gap-5 border-0 px-0 py-3 text-start text-[length:inherit] font-normal leading-[inherit] whitespace-normal"
            onClick={() => update({ view: "analyst", analystView: "events" })}
          >
            <span>{t("下次财报", "Next report")}</span>
            <strong>
              <time dateTime={date}>{formatCalendarDate(date, locale)}</time>{" "}
              <Badge tone="warn">{t("预计日期", "Estimated date")}</Badge>
            </strong>
          </Button>
        )}
        <div className={documentFeedClass}>
          {filings.map((f, i) => {
            const date = str(f.date).slice(0, 10);
            const displayDate = formatCalendarDate(date, locale);
            const title = filingTitle(str(f.form), str(f.title), t);
            return (
              <Card key={i} appearance="plain">
                <time dateTime={date}>{displayDate}</time>
                <a href={safeUrl(str(f.url))} target="_blank" rel="noreferrer"
                  aria-label={date ? title + " · " + displayDate : title}>
                  {title} <ArrowUpRight size={14} className="inline" aria-hidden="true" />
                </a>
              </Card>
            );
          })}
        </div>
      </Panel>
      {impact && impact.exposureValueGbp > 0 && (
        <Panel
          bare
          className="mx-bento-wide"
          title={
            <Link className={rankingLinkClass} href={`/holdings?q=${encodeURIComponent(data.ticker)}`}>
              {t("我的敞口", "My exposure")}
              <ArrowRight size={16} aria-hidden="true" />
            </Link>
          }
        >
          <div className={metricGridClass}>
            <Metric
              label={t("直接持有", "Direct")}
              value={currency(impact.directValueGbp)}
            />
            <Metric
              label={t("基金内持有", "Via funds")}
              value={currency(impact.indirectValueGbp)}
            />
            <Metric
              label={t("组合占比", "Portfolio weight")}
              value={percent(impact.allocationPct)}
            />
            <Metric
              label={t("持有账户", "Accounts")}
              value={
                impact.holdingAccounts
                  .map((a) => (a === "A" ? "Invest" : a === "B" ? "ISA" : a))
                  .join(" · ") || "—"
              }
            />
          </div>
          {impact.etfContributors.length > 0 && (
            <Disclosure>
              <summary>{t("基金来源", "Fund contributors")}</summary>
              <Facts
                rows={impact.etfContributors.map((raw) => {
                  const r = object(raw);
                  return [
                    `${str(r.ticker ?? r.fundTicker ?? r.etf)}${r.asOf ? " · " + formatCalendarDate(str(r.asOf), locale) : ""}`,
                    currency(r.valueGbp ?? r.exposureValueGbp),
                  ];
                })}
              />
            </Disclosure>
          )}
        </Panel>
      )}
    </Bento>
  );
}
