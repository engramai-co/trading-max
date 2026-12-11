import type { UIMessage } from "ai";
import type { Locale } from "@/components/locale-provider";
import { object, str } from "../data";
import { readableDates } from "./evidence";
import { formatTurnContext } from "./turn-context";

type Words = readonly [zh: string, en: string];

export type WorkStepStatus =
  | "running"
  | "awaiting_approval"
  | "confirmed"
  | "declined"
  | "complete"
  | "recovered"
  | "failed"
  | "interrupted"
  | "skipped"
  | "unavailable";

export type WorkStep = {
  id: string;
  label: string;
  source?: string;
  detail?: string;
  status: WorkStepStatus;
};

const FALLBACK_STEP: Words = ["读取工作区数据", "Read workspace data"];

const TOOL_STEP_LABELS: Record<string, Words> = {
  portfolio_overview: ["读取账户记录", "Read account records"],
  list_holdings: ["读取持仓明细", "Read holdings"],
  position_detail: ["查看持仓详情", "Read position details"],
  lookthrough_exposure: ["读取穿透敞口", "Read look-through exposure"],
  period_performance: ["核对区间收益", "Check period performance"],
  compare_benchmarks: ["对比基准回报", "Compare benchmarks"],
  read_research_lens: ["读取研究资料", "Read research lens"],
  read_valuation_evidence: ["核对估值依据", "Check valuation evidence"],
  data_freshness: ["检查数据状态", "Check data freshness"],
  recent_decisions: ["读取近期交易", "Read recent decisions"],
  daily_returns: ["核对每日收益", "Check daily returns"],
  holding_fx_split: ["拆分持股汇率影响", "Split holding FX effect"],
  dated_exposure: ["核对历史敞口", "Check dated exposure"],
  decision_timing_and_habits: ["核对交易时点与习惯", "Check trade timing and habits"],
  review_patterns: ["核对复盘模式", "Check review patterns"],
  price_key_moments: ["核对价格关键时刻", "Check price key moments"],
  research_earnings: ["读取财报与预期", "Read earnings and estimates"],
  research_position: ["核对证券走势与持仓", "Check security price and position"],
  research_headline: ["读取相关报道", "Read dated headlines"],
  company_profile: ["读取公司简介", "Read company profile"],
  news_and_events: ["读取新闻与事件", "Read news and events"],
  upcoming_events: ["读取日程与事件", "Read upcoming events"],
  selected_money: ["核对所选区间盈亏", "Check selected period P&L"],
  selected_daily: ["核对所选区间日收益", "Check selected daily returns"],
  selected_fx: ["核对所选区间汇率影响", "Check selected FX effect"],
  selected_exposure: ["核对所选穿透敞口", "Check selected exposure"],
  market_sector: ["读取板块行情", "Read sector moves"],
  sector_headline: ["读取板块报道", "Read sector headlines"],
  global_map: ["读取全球市场贡献", "Read global market moves"],
  exposure_benchmark: ["对比基准权重", "Compare benchmark weights"],
  update_issue: ["检查更新记录", "Check update record"],
};

const STEP_SOURCES: Record<string, Words> = {
  research_position: ["行情", "Prices"],
  price_key_moments: ["技术", "Technicals"],
  research_headline: ["新闻", "News"],
  news_and_events: ["新闻", "News"],
  decision_timing_and_habits: ["复盘", "Review"],
  recent_decisions: ["复盘", "Review"],
  research_earnings: ["财报", "Financials"],
};

const STATUS_LABELS: Record<WorkStepStatus, Words> = {
  running: ["进行中", "Running"],
  awaiting_approval: ["等待确认", "Awaiting confirmation"],
  confirmed: ["已确认", "Confirmed"],
  declined: ["已拒绝", "Declined"],
  complete: ["已完成", "Complete"],
  recovered: ["已恢复", "Recovered"],
  failed: ["失败", "Failed"],
  interrupted: ["已中断", "Interrupted"],
  skipped: ["已跳过", "Skipped"],
  unavailable: ["暂不可用", "Unavailable"],
};

const ENGLISH_PROGRESSIVE_VERBS: ReadonlyArray<readonly [RegExp, string]> = [
  [/^Read\s+/, "Reading "],
  [/^Check\s+/, "Checking "],
  [/^Compare\s+/, "Comparing "],
  [/^Split\s+/, "Splitting "],
];

export const WORK_TOOL_NAMES = Object.keys(TOOL_STEP_LABELS);

function stepOperationName(toolName: string, output?: unknown): string {
  const evidenceKind = str(object(output).evidence_kind);
  return evidenceKind && Object.hasOwn(TOOL_STEP_LABELS, evidenceKind)
    ? evidenceKind
    : toolName;
}

export function toolStepLabel(toolName: string, locale: Locale, output?: unknown): string {
  const operation = stepOperationName(toolName, output);
  const words = Object.hasOwn(TOOL_STEP_LABELS, operation)
    ? TOOL_STEP_LABELS[operation]
    : FALLBACK_STEP;
  return locale === "en" ? words[1] : words[0];
}

export function toolProgressLabel(label: string, locale: Locale): string {
  if (locale === "zh") return `${label}…`;
  for (const [pattern, replacement] of ENGLISH_PROGRESSIVE_VERBS) {
    if (pattern.test(label)) return `${label.replace(pattern, replacement)}…`;
  }
  return `${label}…`;
}

export function stepStatusLabel(status: WorkStepStatus, locale: Locale): string {
  const words = STATUS_LABELS[status];
  return locale === "en" ? words[1] : words[0];
}

const TICKER_PATTERN = /^[\p{L}\p{N}^=._-]{1,32}$/u;

function readPartMetadata(part: unknown): Record<string, unknown> {
  const record = object(part);
  const callMeta = object(record.callProviderMetadata);
  const providerMeta = object(record.providerMetadata);
  const resultMeta = object(record.resultProviderMetadata);
  return {
    ...providerMeta,
    ...callMeta,
    ...resultMeta,
    pydantic_ai: {
      ...object(providerMeta.pydantic_ai),
      ...object(callMeta.pydantic_ai),
      ...object(resultMeta.pydantic_ai),
    },
  };
}

export function toolProviderOutcome(providerMetadata?: unknown): string {
  const root = object(providerMetadata);
  const pydanticMeta = object(root.pydantic_ai);
  return str(pydanticMeta.outcome) || str(root.outcome);
}

export function resolveToolStepStatus({
  partState,
  isError = false,
  output,
  providerMetadata,
  streaming,
  sameCallRetried = false,
  awaitingApproval = false,
  approvalDecision,
}: {
  partState: string;
  isError?: boolean;
  output?: unknown;
  providerMetadata?: unknown;
  streaming: boolean;
  sameCallRetried?: boolean;
  awaitingApproval?: boolean;
  approvalDecision?: "approved" | "declined" | "closed";
}): WorkStepStatus {
  const outcome = toolProviderOutcome(providerMetadata);
  if (outcome === "interrupted" || outcome === "skipped") {
    return outcome;
  }
  if (
    isError ||
    outcome === "failed" ||
    outcome === "retried" ||
    outcome === "denied" ||
    partState === "output-error" ||
    partState === "output-denied" ||
    partState === "input-error" ||
    partState === "incomplete"
  ) {
    return "failed";
  }
  if (partState === "output-available" || partState === "complete") {
    const record = object(output);
    const outputStatus = str(record.status);
    if (outputStatus === "error") return "failed";
    if (outputStatus === "unavailable" || outputStatus === "not_applicable") {
      return "unavailable";
    }
    if (sameCallRetried) {
      return "recovered";
    }
    return "complete";
  }
  if (approvalDecision === "declined") return "declined";
  if (approvalDecision === "closed") return "interrupted";
  if (approvalDecision === "approved" && !streaming) return "confirmed";
  if (
    awaitingApproval ||
    partState === "requires-action" ||
    (streaming && partState === "approval-requested")
  ) {
    return "awaiting_approval";
  }
  return streaming ? "running" : "unavailable";
}

export function toolStepDetail(args: unknown, result: unknown, locale: Locale, timeZone: string) {
  const output = object(result);
  const data = object(output.data);
  const target = {...object(object(args).args ?? args), ...object(output.bound_arguments)};
  const ticker = str(target.ticker) || str(data.ticker);
  const range = str(target.range) || str(data.range);
  const date = (value: unknown) => /^\d{4}-\d{2}-\d{2}$/.test(str(value)) ? str(value) : "";
  const day = date(target.date);
  const start = date(target.start) || date(data.window_start) || date(data.start);
  const end = date(target.end) || date(data.window_end) || date(data.end);
  const window = day || (start && end && start !== end ? start + " – " + end : end || start);
  const scope = formatTurnContext({scope: str(output.scope) || str(target.scope)}, locale, timeZone);
  return [
    TICKER_PATTERN.test(ticker) && ticker,
    /^(?:[1-9]\d?[DWMY]|YTD|ALL|MAX)$/.test(range) && range,
    window && readableDates(window, locale, timeZone),
    scope,
  ].filter(Boolean).join(" · ");
}

export function extractWorkSteps(
  message: UIMessage | null | undefined,
  streaming: boolean,
  locale: Locale,
  timeZone = "Europe/London",
  priorFailedCallIds?: ReadonlySet<string>,
): WorkStep[] {
  if (!message) return [];
  const steps: WorkStep[] = [];
  const indexById = new Map<string, number>();
  const failedCallIds = new Set<string>(priorFailedCallIds);

  for (let i = 0; i < message.parts.length; i++) {
    const part = message.parts[i];
    const toolName =
      part.type === "dynamic-tool"
        ? part.toolName
        : part.type.startsWith("tool-")
          ? part.type.slice(5)
          : "";
    if (!toolName || !("state" in part) || typeof part.state !== "string") continue;

    const partState: string = part.state;
    const hasCallId = "toolCallId" in part && typeof part.toolCallId === "string" && part.toolCallId.length > 0;
    const callId = hasCallId ? part.toolCallId : `step-${i}`;
    const input = "input" in part ? part.input : undefined;
    const output = "output" in part ? part.output : undefined;
    const providerMetadata = readPartMetadata(part);
    const outcome = toolProviderOutcome(providerMetadata);

    const status = resolveToolStepStatus({
      partState,
      output,
      providerMetadata,
      streaming,
      sameCallRetried: hasCallId && failedCallIds.has(callId),
    });

    if (
      hasCallId &&
      status === "failed" &&
      partState !== "output-denied" &&
      outcome !== "denied"
    ) {
      failedCallIds.add(callId);
    }

    const operation = stepOperationName(toolName, output);
    const source = Object.hasOwn(STEP_SOURCES, operation) ? STEP_SOURCES[operation][locale === "en" ? 1 : 0] : undefined;
    const detail = toolStepDetail(input, output, locale, timeZone);
    const step: WorkStep = {
      ...(source && { source }),
      ...(detail && { detail }),
      id: callId,
      label: toolStepLabel(toolName, locale, output),
      status,
    };
    const existing = indexById.get(callId);
    if (existing !== undefined) {
      steps[existing] = step;
    } else {
      indexById.set(callId, steps.length);
      steps.push(step);
    }
  }

  return steps;
}
