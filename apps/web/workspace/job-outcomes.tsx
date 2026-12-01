"use client";

import { Disclosure } from "@/components/ui/disclosure";
import { useLocale } from "@/components/locale-provider";
import type { JobOutcomes } from "@/lib/types";
import { formatDateTime } from "@/ui/formatters";
import { useCopy } from "./foundation";

type Cause = JobOutcomes["causes"] extends Array<infer Item> | undefined ? Item : never;

/** Groups stage error codes into the part of the service a reader can act on. */
export function causeArea(code: string | null | undefined, t: (zh: string, en: string) => string) {
  const area = (code ?? "").split(".")[0];
  if (code === "job.interrupted") return t("已中断", "Interrupted");
  if (area === "broker") return t("券商同步", "Broker sync");
  if (area === "account") return t("账户计算", "Account calculations");
  if (area === "portfolio") return t("穿透", "Look-through");
  if (area === "research" || area === "market" || area === "reference") return t("研究数据", "Research data");
  if (area === "snapshot" || area === "stage") return t("快照发布", "Snapshot publishing");
  return code || t("未知原因", "Unknown cause");
}

/** Names the cause behind an error code when the backend could identify it. */
export function causeKind(kind: string | null | undefined, t: (zh: string, en: string) => string) {
  if (kind === "network") return t("连接失败", "Connection failed");
  if (kind === "rate_limit") return t("券商限流", "Rate limited");
  if (kind === "reconciliation") return t("持仓与汇总不一致", "Holdings differ from summary");
  return null;
}

export function outcomeSummary(outcomes: JobOutcomes) {
  const { succeeded = 0, failed = 0, interrupted = 0 } = outcomes.totals;
  const finished = succeeded + failed + interrupted;
  const failures = failed + interrupted;
  return { finished, failures, rate: finished ? failures / finished : 0 };
}

/**
 * Whether a failure has been followed by successful updates of the same scope,
 * and how many. Null while the failure is still the latest outcome, or when the
 * service does not report it.
 */
export function recovery(cause: Cause, locale: "zh" | "en", timeZone: string, now?: Date) {
  const count = cause.succeededAfter ?? 0;
  if (!count) return null;
  const amount = count.toLocaleString(locale === "zh" ? "zh-CN" : "en-GB");
  const when = cause.lastSuccessAt ? " · " + formatDateTime(cause.lastSuccessAt, locale, timeZone, now) : "";
  return (locale === "zh" ? `之后已成功 ${amount} 次` : `${amount} successful since`) + when;
}

const outcomeSummaryClass =
  "mt-0 mx-0 mb-mx-md text-[13px] phone-viewport:text-(length:--mx-text-body) phone-viewport:font-normal phone-viewport:leading-[1.5]";

/** Seven days of finished updates; quiet when everything succeeded. */
export function JobOutcomeSummary({
  outcomes,
  scopeLabel,
}: {
  outcomes: JobOutcomes | null | undefined;
  scopeLabel: (scope: string) => string;
}) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  if (!outcomes) return null;
  const { finished, failures, rate } = outcomeSummary(outcomes);
  if (!finished) return null;
  const count = (value: number) => value.toLocaleString(locale === "zh" ? "zh-CN" : "en-GB");
  if (!failures)
    return (
      <p className={outcomeSummaryClass + " mx-muted"}>
        {locale === "zh" ? `近 7 天 ${count(finished)} 次更新全部成功`
          : `${finished === 1 ? "1 update" : "All " + count(finished) + " updates"} in the last 7 days succeeded`}
      </p>
    );
  return (
    <section className={outcomeSummaryClass} aria-label={t("近 7 天失败", "Failures in the last 7 days")}>
      <p className="mt-0 mx-0 mb-[8px]">
        {locale === "zh"
          ? `近 7 天 ${count(finished)} 次更新，${count(failures)} 次失败（${(rate * 100).toFixed(1)}%）`
          : `${count(failures)} of ${count(finished)} ${finished === 1 ? "update" : "updates"} failed in the last 7 days (${(rate * 100).toFixed(1)}%)`}
      </p>
      <ul className="m-0 list-none border-t border-border p-0">
        {(outcomes.causes ?? []).slice(0, 4).map((cause: Cause) => {
          const recovered = recovery(cause, locale, timeZone);
          return (
            <li className="flex flex-wrap items-baseline gap-x-[14px] gap-y-[4px] border-b border-border py-mx-sm tabular-nums wrap-anywhere" key={[cause.errorCode, cause.scope, cause.kind].join("|")}>
              <strong>{causeArea(cause.errorCode, t)}</strong>
              {causeKind(cause.kind, t) && <span>{causeKind(cause.kind, t)}</span>}
              <span>{scopeLabel(cause.scope)}</span>
              {/* A failure that later updates recovered from is history, not an alarm. */}
              <span className={recovered ? undefined : "text-warning"}>{locale === "zh" ? `${count(cause.count)} 次` : `${count(cause.count)}×`}</span>
              {cause.lastAt && (
                <span className="mx-muted">
                  {t("最近 ", "Last ") + formatDateTime(cause.lastAt, locale, timeZone)}
                </span>
              )}
              {recovered && <span className="mx-muted">{recovered}</span>}
              {cause.lastMessage && (
                <Disclosure className="basis-full [min-inline-size:0] text-[0.75rem]">
                  <summary className="font-normal text-muted-foreground hover:text-(--mx-brand)">{t("技术详情", "Technical details")}</summary>
                  <code className="mt-mx-xs block rounded-(--radius-tooltip) bg-muted px-mx-sm py-[8px] text-[0.6875rem] leading-[1.6] whitespace-pre-wrap wrap-anywhere text-muted-foreground">{cause.lastMessage}</code>
                </Disclosure>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

