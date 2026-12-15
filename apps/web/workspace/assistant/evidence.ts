import { citedEventKind } from "@/lib/cited-calendar-event";
import type { components } from "@/lib/api-schema";
import type { Locale } from "@/components/locale-provider";
import { formatCalendarDate, formatDateTime, formatDateTimeInTimeZone } from "@/ui/formatters";
import type { UIMessage } from "ai";
import { object, safeUrl, str, type Json } from "../data";
import { countryName, industryName } from "../exposure-names";
import { PERIOD_MONEY_LABELS } from "../money-readings";
import { habitLabels, isHabit } from "../review-patterns";
import type { PageTurnContext, ResearchTurnContext } from "./context";

export const sourceWords = {
  account: ["账户", "Account"], broker: ["券商", "Broker"], holdings: ["持仓", "Holdings"],
  exposure: ["穿透", "Exposure"], market: ["行情", "Market"], technical: ["技术", "Technicals"],
  financials: ["财报", "Financials"], analysts: ["分析师", "Analysts"], disclosure: ["披露", "Disclosure"],
  review: ["复盘", "Review"], health: ["数据状态", "Data status"], calendar: ["日历", "Calendar"],
  inference: ["推断", "Inference"], publisher: ["披露", "Disclosure"],
} as const;
const verifiedCitation = Symbol("verifiedCitation");
export const blockCitation = Symbol("blockCitation");
export type Evidence = components["schemas"]["ReadingEvidence"] & {
  [verifiedCitation]?: {text: string; field: string; details: CitationDetails};
  [blockCitation]?: true;
};
export type Reading = components["schemas"]["RoleReading"];

export function sourceLabel(evidence: Evidence | null, t: (zh: string, en: string) => string) {
  if (evidence?.source === "publisher" && evidence.publisher) return evidence.publisher;
  const [zh, en] = sourceWords[evidence?.source ?? "inference"];
  return t(zh, en);
}

const destinations: Record<string, [string, Evidence["source"]]> = {
  portfolio_overview: ["/", "account"], period_performance: ["/analytics", "account"], compare_benchmarks: ["/analytics", "market"],
  list_holdings: ["/holdings", "holdings"], position_detail: ["/holdings", "holdings"], lookthrough_exposure: ["/holdings", "exposure"],
  read_research_lens: ["/research", "market"], read_valuation_evidence: ["/research", "financials"], recent_decisions: ["/review", "review"],
  research_position: ["/research", "market"], price_key_moments: ["/research", "technical"],
  research_earnings: ["/research", "financials"], research_headline: ["/research", "publisher"],
  company_profile: ["/research", "disclosure"],
  selected_exposure: ["/holdings","exposure"], selected_daily: ["/analytics","account"],
  selected_fx: ["/analytics","holdings"], sector_headline: ["/sectors","publisher"],
  selected_money: ["/analytics","account"], daily_returns: ["/analytics", "account"], holding_fx_split: ["/analytics","holdings"],
  dated_exposure: ["/holdings","exposure"], exposure_benchmark: ["/holdings","exposure"],
  market_sector: ["/sectors","market"], global_map: ["/sectors","market"], update_issue: ["/settings","health"],
  news_and_events: ["/research","disclosure"], data_freshness: ["/settings", "health"],
  upcoming_events: ["/research", "calendar"],
  decision_timing_and_habits: ["/review", "review"], review_patterns: ["/review", "review"],
};
const lensWords: Record<string, Evidence["source"]> = { technical: "technical", fundamentals: "financials", analyst: "analysts", ledger: "disclosure" };
const snapshotPattern = /^[A-Za-z0-9_-]{1,100}$/;
const dayPattern = /^\d{4}-\d{2}-\d{2}$/;
function externalCitationUrl(value: string) {
  const href = safeUrl(value);
  if (!href) return null;
  const {username, password} = new URL(href);
  return username || password ? null : href;
}

function isBlockMoneyWindow(ref: Evidence) {
  return ref[blockCitation] && ref.tool === "period_performance" &&
    /^\/data\/(window_start|window_end|last_observation)$/.test(ref.arguments?.field ?? "");
}

export function evidenceHref(ref: Evidence): string | null {
  const href = recordHref(ref);
  const args = ref.arguments ?? {};
  const field = ref[verifiedCitation]?.field || args.field;
  if (!href?.startsWith("/") || (!args.snapshotId && !field)) return href;
  const url = new URL(href, "https://workspace.invalid");
  if (args.snapshotId) url.searchParams.set("snapshotId", args.snapshotId);
  if (field && !isBlockMoneyWindow(ref)) url.searchParams.set("field", field);
  return url.pathname + url.search + url.hash;
}

function recordHref(ref: Evidence): string | null {
  if (ref.source === "inference") return null;
  if (!ref.arguments?.rowCitation && ref.tool === "news_and_events" && ref.arguments?.event === "own_trade") {
    const args = ref.arguments;
    if (!args.snapshotId || !args.eventId || !["invest", "isa"].includes(args.scope) ||
        !["buy", "sell"].includes(args.side) || !args.date || !args.ticker) return null;
    const query = new URLSearchParams({
      account:args.scope === "invest" ? "A" : "B",
      decision:[args.date, args.side, args.ticker].join("."), snapshotId:args.snapshotId, evidence:"recent_decisions",
    });
    return "/review?" + query;
  }
  if (!ref.arguments?.rowCitation && (ref.tool === "upcoming_events" || (ref.tool === "news_and_events" && ref.arguments?.eventId && ref.arguments.snapshotId))) {
    const args = ref.arguments ?? {};
    if (args.url) return externalCitationUrl(args.url);
    if (args.holdingTicker && args.eventId) {
      return evidenceHref({...ref, tool:"read_research_lens", arguments:{
        ticker:args.holdingTicker, lens:args.researchEventId ? "analyst" : "overview", event:args.event,
        date:args.date, end:args.endDate, eventId:args.researchEventId,
        snapshotId:args.snapshotId, calendarEventId:args.eventId,
      }});
    }
    return null;
  }
  if (!Object.hasOwn(destinations, ref.tool)) return null;
  const entry = destinations[ref.tool];
  const a = ref.arguments ?? {};
  const decisionEvent = ref.tool === "decision_timing_and_habits" && a.lens === "analyst" && Boolean(a.listing);
  const path = decisionEvent || a.rowCitation ? "/research" : entry[0];
  const params = new URLSearchParams();
  if (ref.tool === "portfolio_overview") {
    if (!snapshotPattern.test(a.snapshotId ?? "") || !Object.hasOwn(scopeNames, a.scope ?? "")) return null;
    params.set("snapshotId", a.snapshotId);
  }
  if (a.snapshotId && ["/holdings","/sectors"].includes(path)) params.set("snapshotId",a.snapshotId);
  if (ref.source === "publisher" && a.url && !(ref.tool === "research_headline" && a.snapshotId)) {
    return externalCitationUrl(a.url);
  }
  const eventSource = decisionEvent || ref.tool === "news_and_events";
  if (eventSource && !a.rowCitation && a.url && /^https:\/\//i.test(a.url)) {
    const original = externalCitationUrl(a.url);
    if (original) return original;
  }
  if (path === "/review") {
    if (a.snapshotId) params.set("snapshotId", a.snapshotId);
    if (a.scope === "invest" || a.scope === "isa") params.set("account", a.scope === "invest" ? "A" : "B");
    if (a.ticker && a.side && a.decision_date) params.set("decision",[a.decision_date,a.side,a.ticker].join("."));
    if (a.ordinal && /^\d+$/.test(a.ordinal)) params.set("reviewOrdinal",a.ordinal);
    const horizon = a.comparedHorizon || a.horizon;
    if (horizon === "20_sessions" || horizon === "to_date") params.set("reviewWindow", horizon);
    const habit = a.habit || a.habitSection;
    if (habit) params.set("habit", habit);
  }
  if (path === "/analytics") {
    const periodMoney = isBlockMoneyWindow(ref) || (ref.tool === "period_performance" && Object.hasOwn(PERIOD_MONEY_LABELS, a.metric));
    const periodReturn = ref[blockCitation] && ref.tool === "period_performance" && a.field?.startsWith("/data/twr/");
    params.set("view", periodMoney || (!periodReturn && ref.tool === "period_performance" && a.range === "1D") ? "money" : "returns");
    if (["daily_returns","selected_money","holding_fx_split","selected_daily","selected_fx"].includes(ref.tool) && a.start && a.end) {
      params.set("view",a.view ?? "returns"); params.set("inspectFrom",a.start); params.set("inspectTo",a.end);
      if (a.snapshotId) params.set("snapshotId",a.snapshotId);
    }
    if (a.range) params.set("range", a.range);
    if (periodMoney && a.start && a.end && a.snapshotId) {
      params.set("moneyFrom", a.start);
      params.set("moneyTo", a.end);
      params.set("snapshotId", a.snapshotId);
    }
    if (a.benchmark) params.set("benchmark", a.benchmark);
    if (ref.tool === "compare_benchmarks") {
      if (!a.snapshotId) return null;
      params.set("snapshotId", a.snapshotId);
    }
    if ((ref.tool === "compare_benchmarks" || periodReturn) && dayPattern.test(a.start ?? "") && dayPattern.test(a.end ?? "")) {
      params.set("returnFrom", a.start);
      params.set("returnTo", a.end);
    }
  }
  if (a.scope && a.scope !== "broker_total") {
    if (path === "/holdings" && ["invest", "isa"].includes(a.scope)) params.set("account", a.scope === "invest" ? "A" : "B");
    else if (path !== "/holdings" && path !== "/review") params.set("scope", a.scope);
  }
  if (["lookthrough_exposure","dated_exposure","exposure_benchmark","selected_exposure"].includes(ref.tool)) {
    params.set("view","lookthrough");
    if (a.dimension) params.set("dimension",a.dimension);
    if (a.category) params.set("category",a.category);
    if (a.group) params.set("group", a.group);
    if (a.entityId) params.set("entityId", a.entityId);
    if (ref.tool === "exposure_benchmark") {
      for (const field of ["benchmarkSource","benchmarkAsOf","benchmarkObservation"]) {
        if (a[field]) params.set(field,a[field]);
      }
    }
  }
  if (path === "/sectors") {
    params.set("market",ref.tool==="global_map" ? "global" : a.market ?? "global");
    if (a.sector) {params.set("sector",a.sector); if(a.market === "global") params.set("view","sectors");}
    if (ref.tool === "global_map" && a.market) params.set("region",a.market);
    if (a.observed) params.set("observed",a.observed);
    if (a.grouping) params.set("grouping",a.grouping);
  }
  if (path === "/settings") params.set("tab", "accounts");
  if (ref.tool === "update_issue" && a.job) params.set("job",a.job);
  if (a.ticker && path === "/holdings") params.set("q", a.ticker);
  if (path === "/research") {
    if (!a.snapshotId && ["research_headline","research_position","research_earnings","price_key_moments"].includes(ref.tool)) {
      if (ref.tool === "research_headline" && a.url) {
        const original = externalCitationUrl(a.url);
        if (original) return original;
      }
      params.set("unavailable","1");
      params.set("evidenceId",ref.evidenceId);
    }
    if (a.snapshotId && ["price_key_moments","research_position","research_earnings","research_headline","news_and_events","upcoming_events"].includes(ref.tool)) {
      params.set("snapshotId",a.snapshotId);
      params.set("evidence",ref.tool);
      params.set("evidenceId",ref.evidenceId);
      if (a.published_series_id) params.set("series",a.published_series_id);
      for (const key of ["date","start","end","eventId","event","field","timezone","eventTicker","market","limit","cursor","reference","observation","unselected"]) {
        if (a[key]) params.set(key,a[key]);
      }
      if (a.kinds && ref.tool === "upcoming_events") {
        for (const kind of a.kinds.split(",")) params.append("kinds", kind);
      }
      if (a.date) params.set("eventDate",a.date);
      if (ref.tool === "research_headline" && ref.source === "publisher" && !a.field) params.set("field","/data/title");
      if (a.ticker) params.set("ticker",a.ticker);
    }
    if (a.index || a.index_id) {
      params.set("type","index"); params.set("index",a.index || a.index_id); params.set("view","price");
      if (a.indexRange) params.set("indexRange",a.indexRange);
      return path + "?" + params;
    }
    const ticker = decisionEvent ? a.listing : a.ticker;
    if (ticker) params.set("ticker", ticker);
    if (ref.tool === "company_profile") {
      for (const key of ["sentence", "sentenceId", "snapshotId"]) if (a[key]) params.set(key, a[key]);
      if (a.snapshotId) params.set("evidenceId", ref.evidenceId);
      if (/^(0|[1-9]\d?)$/.test(a.sentence ?? "")) params.set("field", "/data/sentences/" + a.sentence);
    }
    if (a.analystView) params.set("analystView",a.analystView);
    if (a.date && a.lens === "technical") { params.set("eventDate",a.date); params.set("priceRange","ALL"); params.set("interval","1d"); }
    if (a.event === "filing") params.set("notebook","filings");
    if (a.event === "rating_change") params.set("analystView","actions");
    if (citedEventKind(a.event)) {
      params.set("event", a.event);
      if (a.date) params.set("date", a.date);
      if (a.end) params.set("end", a.end);
      if (a.snapshotId) params.set("snapshotId", a.snapshotId);
      if (a.calendarEventId) params.set("calendarEventId", a.calendarEventId);
      if (a.eventId) { params.set("analystView", "events"); params.set("eventId", a.eventId); }
    }
    params.set("view", ref.tool === "read_valuation_evidence" ? "valuation" : a.lens || "overview");
  }
  const section = a.analystView === "ratings" ? "actions" : a.analystView;
  if (eventSource && a.lens === "analyst" && ["actions", "events"].includes(section)) {
    params.set("analystView", section);
    if (a.snapshotId) params.set("snapshotId", a.snapshotId);
    if (a.calendarEventId) params.set("calendarEventId", a.calendarEventId);
    if (a.date) params.set("date", a.date);
    params.set("evidence",ref.tool);
    return path + "?" + params + "#research-" + section;
  }
  params.set("evidence", ref.tool);
  return path + "?" + params;
}
export function displayTurns(messages: UIMessage[]) {
  const turns: UIMessage[] = [];
  for (const message of messages) {
    const previous = turns.at(-1);
    if (previous?.role === "assistant" && message.role === "assistant") {
      const needsStepBoundary =
        previous.parts.length > 0 &&
        message.parts.length > 0 &&
        message.parts[0]?.type !== "step-start";
      previous.parts = needsStepBoundary
        ? [...previous.parts, { type: "step-start" }, ...message.parts]
        : [...previous.parts, ...message.parts];
    } else {
      turns.push({ ...message });
    }
  }
  return turns;
}
export function evidenceArguments(args: Json, output: Json): Record<string, string> {
  const effective = {...args, ...object(output.bound_arguments)};
  return Object.fromEntries(Object.entries(effective).filter((p): p is [string, string] => typeof p[1] === "string"));
}

export function completedEvidence(message: UIMessage) {
  const refs = new Map<string, { ref: Evidence; output: Json }>();
  const ambiguous = new Set<string>();
  for (const part of message.parts) {
    const tool = part.type === "dynamic-tool" ? part.toolName : part.type.startsWith("tool-") ? part.type.slice(5) : "";
    if (!("state" in part) || part.state !== "output-available" || !Object.hasOwn(destinations, tool)) continue;
    const output = object(part.output);
    const id = str(output.evidence_id);
    if (!id || ambiguous.has(id)) continue;
    const raw = object(object(part.input).args ?? part.input);
    const args = evidenceArguments(raw, output);
    if (tool === "upcoming_events" || tool === "news_and_events") {
      for (const key of ["cursor","limit"]) if (typeof raw[key] === "number") args[key] = String(raw[key]);
    }
    if (tool === "upcoming_events" && Array.isArray(raw.kinds) && raw.kinds.every(kind => typeof kind === "string")) {
      args.kinds = raw.kinds.join(",");
    }
    const ref: Evidence = { evidenceId: id, tool, arguments: args, source: tool === "read_research_lens" && lensWords[args.lens] || destinations[tool][1] };
    if (tool === "research_headline") {
      const status = str(output.status);
      const story = object(output.data);
      if ((status === "unavailable" || status === "not_applicable") && Object.keys(story).length === 0) {
        const internalArgs = Object.fromEntries(Object.entries(args).filter(([key]) => key !== "url"));
        ref.source = "disclosure";
        ref.arguments = internalArgs;
      } else {
        const url = externalCitationUrl(str(story.url));
        if (!url || !str(story.publisher)) continue;
        ref.publisher = str(story.publisher);
        ref.arguments = {...args, url};
      }
    }
    const found = refs.get(id);
    if (found && (JSON.stringify(found.ref) !== JSON.stringify(ref) || JSON.stringify(found.output) !== JSON.stringify(output))) {
      refs.delete(id);
      ambiguous.add(id);
    } else refs.set(id, {ref, output});
  }
  return refs;
}
export function messageEvidence(message: UIMessage) {
  return new Map(Array.from(completedEvidence(message), ([id, result]) => [id, result.ref]));
}
export function chatContext(
  page: string, search: string, timezone: string, selection?: PageTurnContext | null, research?: ResearchTurnContext,
) {
  const currentPage = ["overview", "holdings", "analytics", "sectors", "research", "review", "health", "settings"].includes(page)
    ? page : "overview";
  const symbol = selection?.page === currentPage ? selection.ticker : research?.ticker;
  const ticker = symbol && /^[a-z0-9^=._-]{1,32}$/i.test(symbol) ? symbol : undefined;
  if (selection?.page === currentPage) {
    return { ...selection, ticker, timezone };
  }
  const params = new URLSearchParams(search);
  const benchmark = params.get("benchmark");
  const range = research?.range ?? params.get("range");
  return {
    page: currentPage, timezone,
    scope: params.get("scope") ?? (["overview", "holdings", "review"].includes(currentPage) && !research ? "broker_total" : undefined),
    range: range ?? undefined,
    benchmark: benchmark ?? undefined,
    ticker,
    listing: research?.listing,
    publishedSeriesId: research?.publishedSeriesId,
    start: research?.start,
    end: research?.end,
    lens: research?.lens,
    indexId: research?.indexId,
  };
}

export function observationText(line: components["schemas"]["LinkedObservation"], locale: "zh" | "en", timeZone: string) {
  const text = line[locale];
  const args = line.evidence.arguments;
  if (!args?.instant) return text;
  const day = line.evidence.tool === "sector_headline" ? args.start
    : line.evidence.tool === "upcoming_events" ? args.date : null;
  if (!day || !text.startsWith(day)) return text;
  const instant = new Date(args.instant);
  if (!Number.isFinite(instant.valueOf())) return text;
  return formatDateTimeInTimeZone(instant, locale, timeZone) + text.slice(day.length);
}
export function readerText(line: components["schemas"]["LinkedObservation"], locale: Locale, timeZone: string) {
  return readableDates(observationText(line, locale, timeZone), locale, timeZone);
}

const ISO_INSTANT = /\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})/g;
const ISO_DAY = /(^|[^\d-])(\d{4}-\d{2}-\d{2})(?![\d:T-])/g;
export function readableDates(text: string, locale: Locale, timeZone: string, now: Date | number = Date.now()) {
  return text
    .replace(ISO_INSTANT, (instant) => formatDateTime(instant, locale, timeZone, now))
    .replace(ISO_DAY, (_, before: string, day: string) => before + formatCalendarDate(day, locale, now));
}

const recordNames: Record<string, readonly [string, string]> = {
  portfolio_overview: ["账户概览", "Account overview"],
  period_performance: ["区间表现", "Period performance"],
  compare_benchmarks: ["基准对比", "Benchmark comparison"],
  list_holdings: ["持仓明细", "Holdings record"],
  position_detail: ["持仓明细", "Position record"],
  lookthrough_exposure: ["穿透配置", "Exposure allocation"],
  selected_exposure: ["穿透配置", "Exposure allocation"],
  dated_exposure: ["历史穿透配置", "Historical exposure allocation"],
  exposure_benchmark: ["基准权重", "Benchmark weight"],
  read_research_lens: ["研究记录", "Research observation"],
  read_valuation_evidence: ["估值记录", "Valuation record"],
  company_profile: ["公司资料", "Company profile"],
  recent_decisions: ["交易记录", "Trading record"],
  decision_timing_and_habits: ["决策记录", "Decision record"],
  review_patterns: ["决策习惯", "Decision habits"],
  research_position: ["行情记录", "Price record"],
  price_key_moments: ["日线", "Daily bar"],
  research_earnings: ["业绩记录", "Earnings record"],
  research_headline: ["报道", "News report"],
  selected_daily: ["每日收益", "Daily returns"],
  daily_returns: ["每日收益", "Daily returns"],
  selected_money: ["区间盈亏", "Period P&L"],
  selected_fx: ["汇率归因", "Currency attribution"],
  holding_fx_split: ["汇率归因", "Currency attribution"],
  market_sector: ["板块行情", "Sector moves"],
  global_map: ["全球行情", "Global market moves"],
  sector_headline: ["报道", "News report"],
  update_issue: ["更新任务", "Update task"],
  data_freshness: ["数据状态", "Data status"],
  news_and_events: ["历史事件", "Historical event"],
  upcoming_events: ["日历事件", "Calendar event"],
};

const scopeNames: Record<string, readonly [string, string]> = {
  invest: ["投资账户", "Invest"], isa: ["ISA", "ISA"], cfd: ["CFD", "CFD"],
  broker_total: ["全部投资账户", "All investment accounts"], household: ["家庭账户", "Household"],
};

const recordedDate = (value?: string) => value &&
  /^\d{4}-\d{2}-\d{2}(?:T[^\s]+)?$/.test(value) && Number.isFinite(Date.parse(value)) ? value : "";

type CitationDetails = { start?: string; end?: string; date?: string; scope?: string; subject?: string; event?: { date: string; end: string } };

function citationDetails(ref: Evidence, output: Json, pointer: string): CitationDetails {
  const data = object(output.data);
  const args = ref.arguments ?? {};
  const item = /^\/data\/([a-z_]+)\/(0|[1-9][0-9]{0,4})\/[a-z_]+$/.exec(pointer);
  const rows = item && Object.hasOwn(data, item[1]) && data[item[1]];
  const row = Array.isArray(rows) && item ? object(rows[Number(item[2])]) : {};
  const scope = str(row.scope) || str(output.scope);
  const calendarRow = (ref.tool === "upcoming_events" || ref.tool === "news_and_events") && str(row.evidence_id);
  const eventDate = str(ref.tool === "news_and_events" && pointer.endsWith("/date") ? row.date : row.local_date || row.date);
  return {
    subject: str(row.ticker || row.name) || undefined,
    scope: Object.hasOwn(scopeNames, scope) ? scope : undefined,
    start: recordedDate(str(data.window_start) || str(data.start)) || undefined,
    end: recordedDate(str(data.window_end) || str(data.end)) || undefined,
    date: recordedDate(args.date || str(row.observed_at || row.date || data.date || data.as_of || data.finished_at || data.broker_as_of)) || undefined,
    event: calendarRow && eventDate ? {date:eventDate, end:str(row.end_date)} : undefined,
  };
}

export function verifiedCitationLine(line: {text: string; evidence: Evidence}, output: Json, pointer: string, previewText = line.text) {
  const {text, evidence} = line;
  const field = evidence.arguments?.rowCitation ? evidence.arguments.field || pointer : pointer;
  const details = citationDetails(evidence, output, field);
  const args = evidence.arguments ?? {};
  const scope = evidence.tool === "portfolio_overview" || evidence.tool === "list_holdings" || evidence.tool === "position_detail"
    ? details.scope ?? args.scope : args.scope || details.scope;
  const metric = evidence.tool === "period_performance" ? /^\/data\/([a-z_]+)$/.exec(pointer)?.[1] : undefined;
  const ticker = (evidence.tool === "list_holdings" || evidence.tool === "position_detail") ? details.subject || args.ticker : args.ticker;
  return {text, evidence:{...evidence, arguments:{...args, snapshotId:str(output.snapshot_id),
    ...(scope ? {scope} : {}), ...(metric ? {metric} : {}), ...(ticker ? {ticker} : {}),
  }, [verifiedCitation]:{text: previewText, details, field}}};
}

function canReopen(href: string) {
  const url = new URL(href, "https://workspace.invalid");
  const params = url.searchParams;
  const snapshot = snapshotPattern.test(params.get("snapshotId") ?? "");
  const tool = params.get("evidence");
  switch (url.pathname) {
    case "/":
    case "/review": return snapshot;
    case "/holdings": return snapshot && tool !== "dated_exposure";
    case "/analytics": {
      const from = params.get("moneyFrom"), to = params.get("moneyTo");
      return snapshot && (Boolean(from && to && dayPattern.test(from) && dayPattern.test(to) && from <= to) ||
        (params.has("inspectFrom") && params.has("inspectTo")) || (params.has("returnFrom") && params.has("returnTo")));
    }
    case "/research": return snapshot && (tool === "company_profile"
      ? params.has("evidenceId") && /^(0|[1-9]\d?)$/.test(params.get("sentence") ?? "") && /^[0-9a-f]{8}$/.test(params.get("sentenceId") ?? "")
      : tool === "research_headline"
        ? params.has("evidenceId") && params.get("field") === "/data/title"
        : params.has("evidenceId") ||
      ((Boolean(citedEventKind(params.get("event"))) || ["actions", "events"].includes(params.get("analystView") ?? "")) &&
        (params.has("eventId") || params.has("calendarEventId"))));
    case "/settings": return tool === "update_issue" && params.get("tab") === "accounts" && params.has("job");
    case "/sectors": return false;
    default: return false;
  }
}

export function citationPreview(evidence: Evidence, locale: Locale, timeZone: string, observation?: string) {
  const verified = evidence[verifiedCitation];
  const details = verified?.details;
  const target = evidenceHref(evidence);
  const args = evidence.arguments ?? {};
  if (evidence.source === "inference" || !Object.hasOwn(destinations, evidence.tool) || (!target && (!args.snapshotId || args.url))) return null;
  const href = target?.startsWith("/") && !canReopen(target) ? null : target;
  const t = (zh: string, en: string) => locale === "zh" ? zh : en;
  const habit = args.habit || args.habitSection;
  const names = evidence.tool === "review_patterns" && isHabit(habit) ? habitLabels[habit]
    : Object.hasOwn(recordNames, evidence.tool) ? recordNames[evidence.tool] : null;
  const name = names ? t(...names) : sourceLabel(evidence, t);
  const category = args.dimension === "country" ? countryName(args.category, locale)
    : args.dimension === "sector" || args.dimension === "gics" ? industryName(args.category, locale) : args.category;
  const subject = args.holdingTicker || details?.subject || args.ticker || args.listing || args.benchmarkSource || category || args.index || args.index_id || args.market;
  const title = subject && subject !== "MARKET" ? (locale === "zh" ? subject + " " + name : name + " · " + subject) : name;
  const reading = verified?.text ?? observation;
  const chart = evidence.tool === "research_position" || evidence.tool === "price_key_moments";
  const dateText = chart && verified && args.field ? reading?.split(" · ")[1] : reading;
  const window = dateText?.match(chart ? /^\d{4}-\d{2}-\d{2}(?: – \d{4}-\d{2}-\d{2})?(?=$|[\s,，])/
    : /^\d{4}-\d{2}-\d{2}(?: – \d{4}-\d{2}-\d{2})?/)?.[0].split(" – ");
  const calendar = evidence.tool === "upcoming_events" || evidence.tool === "news_and_events";
  const dateValue = args.instant || args.date || args.decision_date || args.reportDate || args.observedAt || args.observed;
  const start = recordedDate(calendar ? details?.event?.date || dateValue : chart ? window?.[0] || dateValue || details?.date
    : dateValue || args.start || args.benchmarkAsOf || details?.start || details?.date || window?.[0]);
  const end = recordedDate(calendar ? details?.event?.end || args.endDate
    : chart ? window?.[1] : args.endDate || args.end || (dateValue ? undefined : details?.end || window?.[1]));
  const date = [start, end && end !== start ? end : ""].filter(Boolean).map(value =>
    value.includes("T") ? formatDateTime(value, locale, timeZone) : formatCalendarDate(value, locale),
  ).join(" – ");
  const scopeKey = details?.scope || args.scope || "";
  const scope = Object.hasOwn(scopeNames, scopeKey) ? t(...scopeNames[scopeKey]) : "";
  const sentence = /^\d{1,2}$/.test(args.sentence ?? "") ? Number(args.sentence) + 1 : null;
  const sentenceLabel = sentence ? t("第 {n} 句", "Sentence {n}").replace("{n}", String(sentence)) : "";
  const formatted = reading && readableDates(reading, locale, timeZone);
  const fact = formatted?.split(" · ")
    .map(part => {
      const suffix = date && part.startsWith(date) ? part.slice(date.length) : "";
      return (chart ? /^[ ,，]/ : /^ /).test(suffix) ? suffix.slice(1).trimStart() : part;
    })
    .filter(part => part !== subject && part !== scope && part !== date).join(" · ")
    .replace(/-(?=(?:[£$€¥])?\d)/g, (minus, offset, text: string) => offset === 0 || /[\s£$€¥(+]/.test(text[offset - 1]) ? "−" : minus);
  const description = evidence.source === "publisher" || (evidence.source === "calendar" && args.url) ? fact : undefined;
  const metric = evidence.tool === "period_performance" && Object.hasOwn(PERIOD_MONEY_LABELS, args.metric)
    ? t(...PERIOD_MONEY_LABELS[args.metric]) : "";
  const context = [title, metric, date, scope, sentenceLabel, description].filter(Boolean).join(" · ");
  return {href:href ?? null, title, date, scope, context, fact, credit: args.credit, external: Boolean(href && /^https?:/.test(href))};
}
