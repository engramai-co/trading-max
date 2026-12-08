import type { UIMessage } from "ai";
import type { Locale } from "@/components/locale-provider";
import { object, str } from "../data";
import { readableDates } from "./evidence";
import { formatTurnContext } from "./turn-context";

type Words = readonly [zh: string, en: string];

export type WorkStepStatus =
  | "running"
  | "complete"
  | "recovered"
  | "failed"
  | "interrupted"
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
  complete: ["已完成", "Complete"],
  recovered: ["已恢复", "Recovered"],
  failed: ["失败", "Failed"],
  interrupted: ["已中断", "Interrupted"],
  unavailable: ["暂不可用", "Unavailable"],
};

const ENGLISH_PROGRESSIVE_VERBS: ReadonlyArray<readonly [RegExp, string]> = [
  [/^Read\s+/, "Reading "],
  [/^Check\s+/, "Checking "],
  [/^Compare\s+/, "Comparing "],
  [/^Split\s+/, "Splitting "],
];

export const WORK_TOOL_NAMES = Object.keys(TOOL_STEP_LABELS);

export function toolStepLabel(toolName: string, locale: Locale): string {
  const words = Object.hasOwn(TOOL_STEP_LABELS, toolName)
    ? TOOL_STEP_LABELS[toolName]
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

const VALID_SCOPES = new Set(["invest", "isa", "cfd", "broker_total", "household"]);
const VALID_BENCHMARKS = new Set(["VOO", "QQQ", "VT", "ALL"]);
const VALID_DOMAINS = new Set(["portfolio", "history", "research", "decisions"]);
const VALID_DIMENSIONS = new Set(["country", "sector", "gics", "company"]);
const TICKER_PATTERN = /^[\p{L}\p{N}^=._-]{1,32}$/u;
const LISTING_PATTERN = /^[A-Za-z0-9]{1,12}:[A-Za-z0-9^=._-]{1,32}$/;
const TOKEN_PATTERN = /^[\p{L}\p{N}:^=._-]{1,64}$/u;

type StepSubject = Record<string, string>;

type PendingFailure = {
  callId: string;
  toolName: string;
  stepIndex: number;
  subject: StepSubject;
  hasUnresolvedSubjectArg: boolean;
};

function readPartMetadata(part: unknown): Record<string, unknown> {
  const record = object(part);
  const callMeta = object(record.callProviderMetadata);
  const providerMeta = object(record.providerMetadata);
  return {
    ...providerMeta,
    ...callMeta,
    pydantic_ai: {
      ...object(providerMeta.pydantic_ai),
      ...object(callMeta.pydantic_ai),
    },
  };
}

export function toolProviderOutcome(providerMetadata?: unknown): string {
  const root = object(providerMetadata);
  const pydanticMeta = object(root.pydantic_ai);
  return str(pydanticMeta.outcome) || str(root.outcome);
}

function explicitRetryTarget(output?: unknown, providerMetadata?: unknown): string {
  const outputRecord = object(output);
  const metaRoot = object(providerMetadata);
  const pydanticMeta = object(metaRoot.pydantic_ai);
  return (
    str(outputRecord.retry_of) ||
    str(outputRecord.retryOf) ||
    str(outputRecord.retried_call_id) ||
    str(outputRecord.retriedCallId) ||
    str(pydanticMeta.retry_of) ||
    str(pydanticMeta.retried_call_id)
  );
}

function extractStepSubject(args: unknown, result: unknown): {
  subject: StepSubject;
  hasUnresolvedSubjectArg: boolean;
} {
  const output = object(result);
  const data = object(output.data);
  const target = { ...object(object(args).args ?? args), ...object(output.bound_arguments) };
  const subject: StepSubject = {};
  let hasUnresolvedSubjectArg = false;

  const rawTicker = (str(target.ticker) || str(target.holdingTicker) || str(data.ticker)).trim();
  if (rawTicker) {
    if (TICKER_PATTERN.test(rawTicker)) subject.ticker = rawTicker.toUpperCase();
    else hasUnresolvedSubjectArg = true;
  }

  const rawListing = str(target.listing).trim();
  if (rawListing) {
    if (LISTING_PATTERN.test(rawListing)) subject.listing = rawListing.toUpperCase();
    else hasUnresolvedSubjectArg = true;
  }

  const rawScope = (str(target.scope) || str(output.scope)).trim().toLowerCase();
  if (rawScope) {
    if (VALID_SCOPES.has(rawScope)) subject.scope = rawScope;
    else hasUnresolvedSubjectArg = true;
  }

  const rawBenchmark = str(target.benchmark).trim().toUpperCase();
  if (rawBenchmark) {
    if (VALID_BENCHMARKS.has(rawBenchmark)) subject.benchmark = rawBenchmark;
    else hasUnresolvedSubjectArg = true;
  }

  const rawDomain = str(target.domain).trim().toLowerCase();
  if (rawDomain) {
    if (VALID_DOMAINS.has(rawDomain)) subject.domain = rawDomain;
    else hasUnresolvedSubjectArg = true;
  }

  const rawDimension = str(target.dimension).trim().toLowerCase();
  if (rawDimension) {
    if (VALID_DIMENSIONS.has(rawDimension)) subject.dimension = rawDimension;
    else hasUnresolvedSubjectArg = true;
  }

  const tokenFields: ReadonlyArray<readonly [string, string]> = [
    ["index", str(target.index_id) || str(target.index)],
    ["market", str(target.market)],
    ["sector", str(target.sector)],
    ["job", str(target.job)],
    ["habit", str(target.habit) || str(target.habitSection)],
    ["category", str(target.category)],
    ["entityId", str(target.entityId) || str(target.entity_id)],
    ["eventId", str(target.eventId) || str(target.event_id)],
  ];
  for (const [key, raw] of tokenFields) {
    const trimmed = raw.trim();
    if (trimmed) {
      if (TOKEN_PATTERN.test(trimmed)) subject[key] = trimmed.toLowerCase();
      else hasUnresolvedSubjectArg = true;
    }
  }

  return { subject, hasUnresolvedSubjectArg };
}

function subjectsMatchForRecovery(failed: PendingFailure, current: StepSubject): boolean {
  const failedKeys = Object.keys(failed.subject);
  const currentKeys = Object.keys(current);
  if (failedKeys.length === 0) {
    return true;
  }
  for (const key of failedKeys) {
    if (current[key] !== failed.subject[key]) return false;
  }
  if (!failed.hasUnresolvedSubjectArg) {
    for (const key of currentKeys) {
      if (!Object.hasOwn(failed.subject, key)) return false;
    }
  }
  return true;
}

export function resolveToolStepStatus({
  partState,
  isError = false,
  output,
  providerMetadata,
  streaming,
  priorToolFailed = false,
}: {
  partState: string;
  isError?: boolean;
  output?: unknown;
  providerMetadata?: unknown;
  streaming: boolean;
  priorToolFailed?: boolean;
}): WorkStepStatus {
  const outcome = toolProviderOutcome(providerMetadata);
  if (outcome === "interrupted") {
    return "interrupted";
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
    if (outputStatus === "recovered" || record.recovered === true || priorToolFailed) {
      return "recovered";
    }
    return "complete";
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
): WorkStep[] {
  if (!message) return [];
  const steps: WorkStep[] = [];
  const indexById = new Map<string, number>();
  const pendingFailures: PendingFailure[] = [];
  let stepIndex = 0;

  for (let i = 0; i < message.parts.length; i++) {
    const part = message.parts[i];
    if (part.type === "step-start") {
      stepIndex += 1;
      continue;
    }
    const toolName =
      part.type === "dynamic-tool"
        ? part.toolName
        : part.type.startsWith("tool-")
          ? part.type.slice(5)
          : "";
    if (!toolName || !("state" in part) || typeof part.state !== "string") continue;

    const partState: string = part.state;
    const callId = "toolCallId" in part && typeof part.toolCallId === "string"
      ? part.toolCallId
      : `step-${i}`;
    const input = "input" in part ? part.input : undefined;
    const output = "output" in part ? part.output : undefined;
    const providerMetadata = readPartMetadata(part);
    const outcome = toolProviderOutcome(providerMetadata);
    const { subject, hasUnresolvedSubjectArg } = extractStepSubject(input, output);
    const retryOfCallId = explicitRetryTarget(output, providerMetadata);

    const matchingFailureIndices: number[] = [];
    for (let idx = 0; idx < pendingFailures.length; idx++) {
      const candidate = pendingFailures[idx];
      if (retryOfCallId) {
        if (candidate.callId === retryOfCallId) matchingFailureIndices.push(idx);
        continue;
      }
      if (candidate.callId === callId) {
        matchingFailureIndices.push(idx);
        continue;
      }
      if (
        candidate.toolName === toolName &&
        candidate.stepIndex < stepIndex &&
        subjectsMatchForRecovery(candidate, subject)
      ) {
        matchingFailureIndices.push(idx);
      }
    }

    const status = resolveToolStepStatus({
      partState,
      output,
      providerMetadata,
      streaming,
      priorToolFailed: matchingFailureIndices.length > 0,
    });

    const isRecoverableFailure =
      (status === "failed" && partState !== "output-denied" && outcome !== "denied") ||
      (status === "unavailable" && (partState === "output-available" || partState === "complete"));

    if (isRecoverableFailure) {
      const existingFailure = pendingFailures.findIndex(item => item.callId === callId);
      const entry: PendingFailure = {
        callId,
        toolName,
        stepIndex,
        subject,
        hasUnresolvedSubjectArg: hasUnresolvedSubjectArg || partState === "input-error" || outcome === "retried",
      };
      if (existingFailure >= 0) pendingFailures[existingFailure] = entry;
      else pendingFailures.push(entry);
    } else if (status === "recovered") {
      for (let idx = matchingFailureIndices.length - 1; idx >= 0; idx--) {
        pendingFailures.splice(matchingFailureIndices[idx], 1);
      }
    }

    const source = Object.hasOwn(STEP_SOURCES, toolName) ? STEP_SOURCES[toolName][locale === "en" ? 1 : 0] : undefined;
    const detail = toolStepDetail(input, output, locale, timeZone);
    const step: WorkStep = {
      ...(source && { source }),
      ...(detail && { detail }),
      id: callId,
      label: toolStepLabel(toolName, locale),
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
