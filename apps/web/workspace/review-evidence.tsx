"use client";

import { gridClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import { behaviorObservation, reviewLabel, systemReason } from "./review-copy";
import { useState, type ReactNode } from "react";
import { Bars, HistoryChart } from "./charts";
import { currency, number, object, objects, percent, str, type Json } from "@/workspace/data";
import { numeric } from "@/lib/numeric";
import { EvidenceTable } from "./evidence-table";
import { Facts, Notice, Panel, useCopy } from "./foundation";
import { SelectPicker } from "./picker";

export const field = (data: Json, key: string): unknown =>
  data[key] ??
  data[key.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase())];
type Field = [string, string, string, "money" | "percent" | "number" | "count" | "average" | "days" | "text"];
function detailRows(data: Json, fields: Field[], t: (zh: string, en: string) => string): Array<[ReactNode, ReactNode]> {
  return fields.map(([zh, en, key, format]) => {
    const value = field(data, key);
    return [
      t(zh, en),
      format === "money"
        ? currency(value, "GBP", 2)
        : format === "percent"
          ? percent(value, false, 2)
          : format === "count"
            ? number(value, 0)
            : format === "average"
              ? number(value, 1)
              : format === "days"
                ? (value == null ? "—" : number(value, 0) + (number(value, 0) === "1" ? t(" 天", " day") : t(" 天", " days")))
                : format === "number"
                  ? number(value)
                  : reviewLabel(str(value), t) || "—",
    ];
  });
}
export function DetailFacts({ data, fields }: { data: Json; fields: Field[] }) {
  const t = useCopy();
  return <Facts rows={detailRows(data, fields, t)} />;
}
export function Availability({ data }: { data: Json }) {
  const t = useCopy();
  const reason = str(field(data, "unavailable_reason"));
  const reasons = field(data, "partial_reasons");
  const raw = [reason, ...(Array.isArray(reasons) ? reasons.map(String) : [])].filter(Boolean);
  return <>
    {raw.length ? <SystemNotes values={raw} /> : (data.status === "partial" || data.partial === true) ?
      <Notice tone="warn">{t("记录覆盖不完整。", "Records are partially covered.")}</Notice> : null}
  </>;
}
export function SystemNotes({ values }: { values: string[] }) {
  const t = useCopy();
  const messages = [...new Set(values.filter(Boolean).map((value) => systemReason(value, t)))];
  if (!messages.length) return null;
  return <Notice>
    {messages.map((message) => <p key={message}>{message}</p>)}
    <Disclosure className="mx-chart-data">
      <summary>{t("诊断详情", "Diagnostic details")}</summary>
      {values.map((value, i) => <p key={i}>{value}</p>)}
    </Disclosure>
  </Notice>;
}
const CFD_BEHAVIOR_FIELDS: Field[] = [
  ["已平仓名义本金", "Closed notional", "total_closed_notional", "money"],
  ["平均名义本金", "Average notional", "average_closed_notional", "money"],
  ["收益 / 名义本金", "Return / notional", "net_realised_to_notional_ratio", "percent"],
  ["融资费用 / 名义本金", "Financing / notional", "financing_cost_to_notional_ratio", "percent"],
  ["缺失本金的交易", "Trades missing notional", "missing_notional_trade_count", "number"],
  ["最佳交易占比", "Best trade concentration", "best_trade_concentration", "percent"],
  ["前三笔占比", "Top three concentration", "top_three_trade_concentration", "percent"],
  ["去除最佳交易后", "Without best trade", "net_without_best_trade", "money"],
];
const BEHAVIOR_FIELDS: Field[] = [
  ["交易总金额", "Gross traded notional", "gross_traded_notional_gbp", "money"],
  ["买单数", "Buy orders", "buy_orders", "count"],
  ["卖单数", "Sell orders", "sell_orders", "count"],
  ["交易时平均持仓数", "Average holdings at trades", "average_active_positions_at_trade_events", "average"],
  ["交易时最多持仓数", "Peak holdings at trades", "peak_active_positions_at_trade_events", "count"],
  ["回撤期间买入金额", "Purchases during drawdowns", "drawdown_buy_notional_gbp", "money"],
];
export function BehaviorEvidence({ data, cfd }: { data: Json; cfd: boolean }) {
  const t = useCopy();
  const days = (value: unknown) => (value == null ? "—"
    : number(value, 0) + (number(value, 0) === "1" ? t(" 天", " day") : t(" 天", " days")));
  // Observations read like the facts above them: label left, value right, the evidence under the value.
  const observations = objects(data.observations).flatMap((row): Array<[ReactNode, ReactNode]> => {
    // The purchase total already appears above; do not repeat the same fact.
    if (row.diagnostic === "buy_notional_during_money_drawdown_gbp" && row.value === field(data, "drawdown_buy_notional_gbp")) return [];
    const evidence = object(row.evidence);
    const diagnostic = behaviorObservation(str(row.diagnostic), row.value, t);
    const result = field(evidence, "result_gbp");
    const note = row.diagnostic === "winner_vs_loser_holding_days"
      ? t("赢家中位 ", "Winners' median ") + days(field(evidence, "winner_median_days")) + " · " + t("输家 ", "losers' ") + days(field(evidence, "loser_median_days"))
      : [str(evidence.ticker), result == null ? "" : currency(result, "GBP", 2)].filter(Boolean).join(" ");
    return [[
      diagnostic.known ? diagnostic.label : diagnostic.label + " · " + str(row.diagnostic),
      <>
        {diagnostic.value}
        {note && <small>{note}</small>}
      </>,
    ]];
  });
  return (
    <Panel
      title={t("交易行为与收益依赖", "Trading behaviour and concentration")}
      help={t(
        "只描述记录中可观察的行为，不推断动机。",
        "Observable behaviour only; these records do not reveal motives.",
      )}
    >
      <Availability data={data} />
      <Facts
        rows={[
          ...detailRows(data, cfd ? CFD_BEHAVIOR_FIELDS : BEHAVIOR_FIELDS, t),
          ...observations,
        ]}
      />
    </Panel>
  );
}
export function StrategyEvidence({ data }: { data: Json }) {
  const t = useCopy();
  return (
    <Panel
      title={t("策略收益与风险", "Strategy returns and risk")}
      help={t("使用全部可用历史的 TWR，剔除出入金影响。", "Uses TWR over the full available history, excluding the effect of deposits and withdrawals.")}
    >
      <Availability data={data} />
      <DetailFacts
        data={object(data.metrics)}
        fields={[
          [
            "时间加权收益",
            "Time-weighted return",
            "twr_total_return",
            "percent",
          ],
          ["年化收益", "Annualised return", "annualized_return", "percent"],
          [
            "年化波动率",
            "Annualised volatility",
            "annualized_volatility",
            "percent",
          ],
          ["当前回撤", "Current drawdown", "current_drawdown", "percent"],
          ["最大回撤", "Max drawdown", "max_drawdown", "percent"],
          ["Sharpe", "Sharpe", "sharpe_sonia", "number"],
          ["Sortino", "Sortino", "sortino_sonia", "number"],
          ["Calmar", "Calmar", "calmar_ratio", "number"],
          ["信息比率", "Information ratio", "information_ratio", "number"],
          ["基准", "Benchmark", "benchmark_ticker", "text"],
          ["有效期间数", "Valid periods", "periods", "number"],
          ["账户价值数据质量", "Account value data quality", "nav_quality", "text"],
        ]}
      />
      <SystemNotes values={Object.values(object(object(data.metrics).metric_unavailable_reasons)).map(String)} />
    </Panel>
  );
}
export function CfdCashEvidence({ review }: { review: Json }) {
  const t = useCopy();
  const pnl = object(review.realisedPnl);
  const cash = object(review.cashFlows);
  const series = objects(review.realisedSeries);
  return (
    <>
      <div className={gridClass}>
        <Panel
          title={t("账户与家庭出入金", "Account and household deposits and withdrawals")}
        >
          <DetailFacts
            data={cash}
            fields={[
              ["入金", "Deposits", "deposits", "money"],
              ["出金", "Withdrawals", "withdrawals", "money"],
              ["内部转移", "Internal transfers", "internal_transfers", "money"],
              ["调整", "Adjustments", "adjustments", "money"],
              ["账户出入金", "Account deposits and withdrawals", "account_cash_flow", "money"],
              [
                "家庭外部出入金",
                "Household external deposits and withdrawals",
                "household_external_flow",
                "money",
              ],
            ]}
          />
          <Notice>
            {t(
              "账户间转移改变单账户资金，不一定改变家庭外部投入。",
              "Transfers between accounts change each account’s deposits and withdrawals, but not necessarily the household’s.",
            )}
          </Notice>
        </Panel>
        <Panel
          title={t("从毛收益到净盈亏", "From gross returns to net P&L")}
        >
          <DetailFacts
            data={pnl}
            fields={[
              [
                "已平仓毛收益",
                "Closed gross result",
                "closed_gross_result",
                "money",
              ],
              ["换汇费用", "FX fees", "fx_fees", "money"],
              ["扣除换汇费用后", "After FX fees", "closed_after_fx", "money"],
              ["隔夜利息", "Overnight interest", "overnight_interest", "money"],
              [
                "分红调整",
                "Dividend adjustment",
                "dividend_adjustment",
                "money",
              ],
              [
                "已实现净盈亏",
                "Net realised P&L",
                "net_realised_pnl",
                "money",
              ],
              [
                "融资拖累 / 毛收益",
                "Financing drag / gross",
                "financing_drag_to_gross_ratio",
                "percent",
              ],
              [
                "融资拖累 / 净盈亏",
                "Financing drag / net P&L",
                "financing_drag_to_net_ratio",
                "percent",
              ],
            ]}
          />
        </Panel>
      </div>
      <Panel
        title={t("已实现现金权益记录", "Realised cash equity history")}
        help={t("现金权益不含未平仓浮动盈亏。", "Cash equity excludes unrealised P&L on open positions.")}
      >
        <HistoryChart
          label={t("CFD 已实现权益代理", "CFD realised equity proxy")}
          dates={series.map((r) => str(r.occurredAt))}
          lines={[
            {
              name: t("权益代理", "Equity proxy"),
              values: series.map((r) => numeric(r.realisedCashEquityProxy)),
            },
            {
              name: t("累计已实现盈亏", "Cumulative realised P&L"),
              values: series.map((r) => numeric(r.cumulativeRealisedPnl)),
              colour: "accent",
            },
          ]}
        />
        <EvidenceTable
          rows={series}
          label={t("CFD 事件", "CFD events")}
          columns={[
            { label: t("时间", "Time"), value: (r) => str(r.occurredAt) },
            { label: t("类型", "Type"), value: (r) => reviewLabel(str(r.recordType), t) },
            {
              label: t("净入金变化", "Net deposit change"),
              value: (r) => currency(r.accountCashFlowChange, "GBP", 2),
              numeric: true,
            },
            {
              label: t("已实现盈亏变化", "Realised P&L change"),
              value: (r) => currency(r.realisedPnlChange, "GBP", 2),
              numeric: true,
            },
            {
              label: t("累计净入金", "Cumulative net deposits"),
              value: (r) => currency(r.cumulativeAccountCashFlow, "GBP", 2),
              numeric: true,
            },
            {
              label: t("权益代理", "Equity proxy"),
              value: (r) => currency(r.realisedCashEquityProxy, "GBP", 2),
              numeric: true,
            },
            {
              label: t("回撤", "Drawdown"),
              value: (r) => currency(r.realisedPnlDrawdown, "GBP", 2),
              numeric: true,
            },
          ]}
        />
      </Panel>
    </>
  );
}
export function EndingEvidence({ data }: { data: Json }) {
  const t = useCopy();
  const [dimension, setDimension] = useState("country");
  const exposures = object(data.exposures);
  const current = object(exposures[dimension]);
  const rows = objects(current.buckets);
  return (
    <>
      <Panel
        title={t("期末集中度", "Concentration at the review endpoint")}
        help={t(
          "HHI 是各持仓占比的平方和；越接近 1 越集中。有效持仓数为其倒数。分母为期末已投资市值。",
          "HHI is the sum of squared holding weights; closer to 1 means greater concentration. Effective holdings is its reciprocal. Weights use invested value at the review endpoint.",
        )}
      >
        <Availability data={data} />
        <DetailFacts
          data={object(data.concentration)}
          fields={[
            ["HHI 集中度", "HHI concentration", "hhi", "number"],
            [
              "有效持仓数",
              "Effective holdings",
              "effective_positions",
              "number",
            ],
            ["最大持仓占比", "Largest holding", "largest_weight", "percent"],
            [
              "前三持仓占比",
              "Top three holdings",
              "top_three_weight",
              "percent",
            ],
          ]}
        />
      </Panel>
      <Panel title={t("期末持仓明细", "Ending holdings")}>
        <EvidenceTable
          label={t("期末持仓", "Ending holdings")}
          rows={objects(data.holdings)}
          columns={[
            { label: t("名称", "Name"), value: (r) => str(r.ticker) },
            {
              label: t("数量", "Quantity"),
              value: (r) => number(r.quantity),
              numeric: true,
            },
            {
              label: t("成本", "Cost"),
              value: (r) => currency(field(r, "total_cost_gbp")),
              numeric: true,
            },
            {
              label: t("市值", "Value"),
              value: (r) => currency(field(r, "current_value_gbp")),
              numeric: true,
            },
            {
              label: t("浮动盈亏", "Unrealised P&L"),
              value: (r) => currency(field(r, "unrealized_pnl_gbp")),
              numeric: true,
            },
            {
              label: t("已投资占比", "Invested weight"),
              value: (r) => percent(r.weight),
              numeric: true,
            },
          ]}
        />
      </Panel>
      <Panel
        title={t("这个账户的期末敞口", "This account’s ending exposures")}
        action={
          <SelectPicker
            className="phone:w-[180px]"
            aria-label={t("期末敞口维度", "Ending exposure dimension")}
            value={dimension}
            onChange={(v) => setDimension(v ?? "country")}
            options={[
              { value: "country", label: t("国家/地区", "Country") },
              { value: "industry", label: t("行业", "Industry") },
              { value: "currency", label: t("币种", "Currency") },
              { value: "direction", label: t("方向", "Direction") },
            ]}
          />
        }
      >
        <Availability data={current} />
        <Bars
          label={t("期末敞口金额", "Ending exposure value")}
          labels={rows.slice(0, 12).map((r) => reviewLabel(str(r.label), t))}
          values={rows.slice(0, 12).map((r) => numeric(field(r, "value_gbp")))}
        />
        <EvidenceTable
          key={dimension}
          label={t("全部期末敞口", "All ending exposures")}
          rows={rows}
          columns={[
            { label: t("分类", "Category"), value: (r) => reviewLabel(str(r.label), t) },
            {
              label: t("金额", "Value"),
              value: (r) => currency(field(r, "value_gbp")),
              numeric: true,
            },
            {
              label: t("权重", "Weight"),
              value: (r) => percent(r.weight),
              numeric: true,
            },
          ]}
        />
      </Panel>
    </>
  );
}
