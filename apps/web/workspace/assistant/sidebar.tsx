"use client";

import { Disclosure } from "@/components/ui/disclosure";
import { Button } from "@/components/ui/button";
import { AlertDialogDescription } from "@/components/ui/alert-dialog";
import { CopyButton } from "@/components/ui/copy-button";
import { formatDateTime } from "@/ui/formatters";
import type { components } from "@/lib/api-schema";
import { useBreakpoint } from "@/lib/hooks";
import { cn } from "@/lib/utils";
import { WorkspaceAlertDialog } from "../overlay";
import { AssistantRuntimeProvider, AuiConfig, ThreadPrimitive, Tools } from "@assistant-ui/react";
import { useAISDKRuntime } from "@assistant-ui/react-ai-sdk";

import { useChat } from "@ai-sdk/react";
import { DefaultChatTransport, isToolUIPart, lastAssistantMessageIsCompleteWithApprovalResponses, type UIMessage, type UIMessageChunk } from "ai";
import { hashKey, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowDown, ArrowUp, ChartNoAxesCombined, ChevronDown, ChevronRight,
  ChevronLeft, Circle, History as HistoryIcon, PanelRightClose, Pencil, RotateCw, Square, SquarePen, Trash, X,
} from "lucide-react";
import { useSearchParams } from "next/navigation";
import { Fragment, memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ChainOfThoughtStep } from "@/components/ai-elements/chain-of-thought";
import { Loader } from "@/components/ai-elements/loader";
import { Shimmer } from "@/components/ai-elements/shimmer";
import { useLocale } from "@/components/locale-provider";
import { ASSISTANT_NAME, conversationsErasedEvent } from "../assistant-settings";
import { ApiError, api, number, object, readApi, str } from "../data";
import { useCopy } from "../foundation";
import { isImeComposing } from "../shortcut-platform";
import { CardTitle, EvidenceLink, ReadingLines } from "./cards";
import { VerifiedBlockReply } from "./answer-blocks";
import { useAssistant, type RoleCard } from "./context";
import {
  captureReadingAnchor,
  focusAssistantControl,
  focusTranscriptOnJump,
  handoffCompletedStatusFocus,
  handoffRetryFocus,
  restoreReadingAnchor,
  type ReadingAnchorSnapshot,
} from "./focus";
import {
  answerBlocks, blockReplyText, hasAnswerBlocks, readTurnOutcome, replyText, turnOutcomeText,
  verifiedInterruptedLines, verifiedLines,
} from "./chat-reply";
import { blockCitation, citationPreview, readableDates, sourceLabel } from "./evidence";
import { phoneRecordHref, useAssistantRecordNavigation } from "./citation";
import Link from "../link";
import { AssistantStatusAnnouncer } from "./status-announcer";
import {
  extractTurnContext,
  formatTurnContext,
  resolveTurnTarget,
  type TurnContext,
} from "./turn-context";
import {
  advanceServerVerifyingChunk,
  hasVerifiableAnswerProgress,
  INITIAL_SERVER_VERIFYING_STEP,
  resolveTurnPhase,
  selectLiveAnnouncementSignal,
  type AnnouncementSignal,
  type ServerVerifyingStepState,
} from "./turn-phase";
import {
  INITIAL_TURN_STORE,
  assistantMessageForUserTurn,
  beginTurnAttempt,
  failureCode,
  isRetryableStatus,
  pairConversationTurns,
  retryRequestId,
  settleTurnAttempt,
  shouldRestoreDraftOnStop,
  stopTurnAttempt,
  turnAnnouncementText,
  turnStatusText,
  withoutPublication,
  type TurnRecord,
  type TurnStore,
} from "./turn-state";
import { extractWorkSteps, stepStatusLabel, toolProviderOutcome, type WorkStep } from "./work-steps";
import { ChatWorkSteps, WorkStepIcon, workToolkit } from "./tool-ui";
import { HoldingsPicker } from "./holdings-picker";
import { PriceRecord } from "./price-record";
import { readingSourceClass } from "./reading-classes";
import {
  assistantAnswerClass, assistantHeadingClass, assistantSparkClass, assistantStatusClass,
  assistantStepListClass, assistantStepStatusClass, assistantThreadClass, assistantTranscriptClass,
  assistantTurnBodyClass, assistantTurnStatusClass,
} from "./sidebar-classes";

const questionClass = [
  "min-h-[40px] appearance-none rounded-(--radius-control) border border-solid border-border bg-muted px-3.5 py-2 text-start text-[13px]/[1.4] text-foreground",
  "pointer-coarse:min-h-[44px] enabled:hover:bg-(--ghost-hover)",
].join(" ");
const questionButtonClass = questionClass + " disabled:opacity-50";
const composerInputClass = [
  "mx-assistant-input min-w-0 not-supports-[field-sizing:content]:grid",
  "not-supports-[field-sizing:content]:[&>textarea,&::after]:[grid-area:1/1]",
  'not-supports-[field-sizing:content]:after:content-[attr(data-value)_"_"]',
  "not-supports-[field-sizing:content]:after:invisible not-supports-[field-sizing:content]:after:pointer-events-none not-supports-[field-sizing:content]:after:overflow-hidden",
  "[&>textarea,&::after]:box-border [&>textarea,&::after]:block [&>textarea,&::after]:min-h-[36px]",
  "[&>textarea,&::after]:max-h-[min(132px,28dvh,var(--assistant-draft-max,132px))] [&>textarea,&::after]:w-full [&>textarea,&::after]:border-0",
  "[&>textarea,&::after]:px-0.5 [&>textarea,&::after]:py-1 [&>textarea,&::after]:whitespace-pre-wrap [&>textarea,&::after]:wrap-anywhere",
  "[&>textarea,&::after]:[line-height:22px] pointer-coarse:[&>textarea,&::after]:[font-size:16px]",
].join(" ");
const questionsClass = "mx-assistant-questions mt-[18px] grid justify-items-start gap-2";
const turnActionsClass = "mx-assistant-turn-actions -mx-[8px] -mt-[6px] flex flex-wrap items-center gap-1 text-muted-foreground";
const editActionClass = [
  "mx-assistant-edit absolute! [inset-block-start:0] end-[calc(100%+3px)] opacity-0",
  "enabled:focus-visible:opacity-100 pointer-coarse:enabled:opacity-100 [.mx-turn-user:hover_&:enabled]:opacity-100",
].join(" ");
const retryActionClass = [
  "appearance-none rounded-(--radius-control) border border-solid border-border bg-muted px-3 py-[7px]",
  "motion-safe:transition-[background-color,transform] motion-safe:duration-150 motion-safe:ease-[cubic-bezier(0.23,1,0.32,1)]",
  "motion-safe:enabled:active:scale-[0.97] [@media(hover:hover)_and_(pointer:fine)]:enabled:hover:bg-(--ghost-hover)",
].join(" ");
const assistantTurnClass = [
  "mx-assistant-turn mx-turn-assistant mt-[5px] [&_.mx-reading-source]:[font-size:0.8125rem]",
  "[&_.mx-reading-line]:mb-4 [&_.mx-reading-line]:p-0 [&_.mx-reading-line]:text-[0.875rem]/[1.375rem] [&_.mx-reading-line]:text-foreground",
].join(" ");
const noteClass = "mx-assistant-note text-[0.8125rem]/[inherit] text-muted-foreground";

function makeConversationId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

type AttemptState = {
  id: number;
  userMessageId: string;
  sawFinish: boolean;
  sawAbort: boolean;
  errorCode?: string;
  httpStatus?: number;
  recoveredMessages?: UIMessage[];
  snapshotId?: string;
  draftRevision: number;
  stopped: boolean;
  startedAt?: number;
  requestContext: Record<string, unknown>;
  toolStarts: Map<string, number>;
  verifyingStep: ServerVerifyingStepState;
};

function attemptDuration(attempt: AttemptState) {
  return attempt.startedAt === undefined ? 0 : Math.round((performance.now() - attempt.startedAt) / 1000);
}

function needsApproval(message: UIMessage | null | undefined) {
  return message?.role === "assistant" && message.parts.some(part => isToolUIPart(part) && part.state === "approval-requested");
}

export class TurnTrackingTransport extends DefaultChatTransport<UIMessage> {
  private attempt: AttemptState | null = null;

  constructor(
    private readonly onToolElapsed: (userId: string, callId: string, elapsedMs: number) => void,
    private readonly onToolFailed: (userId: string, callId: string) => void,
    private readonly onServerVerifyingChange: (userId: string, verifying: boolean) => void,
  ) {
    super({
      api: "/api/backend/assistant/chat?format=references",
      prepareSendMessagesRequest: ({ id, messages, body }) => ({
        body: { context: this.attempt?.requestContext, ...body, id, trigger: "submit-message", messages: messages.slice(-1) },
      }),
      fetch: async (input, init) => {
        if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
        const attempt = this.attempt;
        const response = await globalThis.fetch(input, init);
        if (attempt && !attempt.stopped && !init?.signal?.aborted) {
          attempt.httpStatus = response.status;
          const snapshotId = response.headers.get("x-assistant-snapshot-id");
          if (response.ok && snapshotId && /^[A-Za-z0-9_-]{1,100}$/.test(snapshotId)) {
            attempt.snapshotId = snapshotId;
          }
        }
        return response;
      },
    });
  }

  hasAttempt() {
    return this.attempt !== null;
  }

  resumeAttempt(attempt: AttemptState) {
    this.onServerVerifyingChange(attempt.userMessageId, false);
    this.attempt = {
      ...attempt, sawFinish: false, sawAbort: false, errorCode: undefined, httpStatus: undefined,
      startedAt: attempt.startedAt ?? performance.now(),
      requestContext: attempt.snapshotId ? { ...attempt.requestContext, snapshotId: attempt.snapshotId } : attempt.requestContext,
      verifyingStep: INITIAL_SERVER_VERIFYING_STEP,
    };
  }

  startAttempt(attempt: Omit<AttemptState, "startedAt" | "toolStarts" | "verifyingStep">) {
    this.onServerVerifyingChange(attempt.userMessageId, false);
    this.attempt = {
      ...attempt,
      startedAt: performance.now(),
      toolStarts: new Map(),
      verifyingStep: INITIAL_SERVER_VERIFYING_STEP,
    };
  }

  recordError(message: string) {
    const attempt = this.attempt;
    if (attempt && !attempt.stopped) attempt.errorCode = failureCode(message, attempt.httpStatus);
  }

  stopAttempt() {
    const attempt = this.attempt;
    if (!attempt || attempt.stopped) return null;
    attempt.stopped = true;
    attempt.verifyingStep = INITIAL_SERVER_VERIFYING_STEP;
    this.onServerVerifyingChange(attempt.userMessageId, false);
    return attempt;
  }

  finishAttempt() {
    const attempt = this.attempt;
    this.attempt = null;
    if (attempt) {
      attempt.verifyingStep = INITIAL_SERVER_VERIFYING_STEP;
      this.onServerVerifyingChange(attempt.userMessageId, false);
    }
    return attempt?.stopped ? null : attempt;
  }

  override async sendMessages(
    options: Parameters<DefaultChatTransport<UIMessage>["sendMessages"]>[0],
  ) {
    const attempt = this.attempt;
    const stream = await super.sendMessages(options).catch(async (error: unknown) => {
      if (attempt?.httpStatus !== 409 || !(error instanceof Error) ||
          failureCode(error.message, 409) !== "assistant_request_completed") throw error;
      const path = "/assistant/conversations/" + encodeURIComponent(options.chatId);
      const signal = options.abortSignal ?? new AbortController().signal;
      attempt.httpStatus = undefined;
      const { messages } = await readApi<{ messages: UIMessage[] }>(path, signal).catch(cause => {
        if (signal.aborted) throw cause;
        throw new Error("assistant_history_unavailable", { cause });
      });
      const index = messages.findIndex(message => message.role === "user" && message.id === attempt.userMessageId);
      const prompt = options.messages.at(-1)?.parts[0];
      const saved = messages[index]?.parts[0];
      const outcome = readTurnOutcome(assistantMessageForUserTurn(messages, attempt.userMessageId));
      if (prompt?.type !== "text" || saved?.type !== "text" || prompt.text !== saved.text ||
          !outcome || outcome === "interrupted" || outcome === "failed") {
        throw new Error("assistant_history_unavailable");
      }
      attempt.snapshotId = extractTurnContext(messages[index])?.snapshotId;
      attempt.recoveredMessages = [...options.messages.slice(0, -1), ...messages.slice(index)];
      return new ReadableStream<UIMessageChunk>({ start(controller) { controller.close(); } });
    });
    if (!attempt) return stream;
    if (options.abortSignal?.aborted) {
      await stream.cancel().catch(() => undefined);
      throw new DOMException("Aborted", "AbortError");
    }
    const onToolElapsed = this.onToolElapsed;
    const onToolFailed = this.onToolFailed;
    const onServerVerifyingChange = this.onServerVerifyingChange;
    return stream.pipeThrough(
      new TransformStream<UIMessageChunk, UIMessageChunk>({
        transform(chunk, controller) {
          if (attempt.stopped || options.abortSignal?.aborted) return;
          const prevVerifying = attempt.verifyingStep.verifying;
          attempt.verifyingStep = advanceServerVerifyingChunk(attempt.verifyingStep, chunk);
          if (attempt.verifyingStep.verifying !== prevVerifying) {
            onServerVerifyingChange(attempt.userMessageId, attempt.verifyingStep.verifying);
          }
          if (chunk.type === "finish") attempt.sawFinish = true;
          else if (chunk.type === "abort") attempt.sawAbort = true;
          else if (chunk.type === "tool-input-start" || chunk.type === "tool-input-available") {
            if (!attempt.toolStarts.has(chunk.toolCallId)) attempt.toolStarts.set(chunk.toolCallId, performance.now());
          } else if ((chunk.type === "tool-output-available" && !chunk.preliminary) ||
              chunk.type === "tool-output-error" || chunk.type === "tool-output-denied" || chunk.type === "tool-input-error") {
            const outputStatus =
              chunk.type === "tool-output-available" ? str(object(chunk.output).status) : "";
            const skipped = chunk.type === "tool-input-error" &&
              toolProviderOutcome(chunk.providerMetadata) === "skipped";
            if (!skipped && (
              chunk.type === "tool-output-error" ||
              chunk.type === "tool-input-error" ||
              outputStatus === "error"
            )) {
              onToolFailed(attempt.userMessageId, chunk.toolCallId);
            }
            const start = attempt.toolStarts.get(chunk.toolCallId);
            if (start !== undefined) {
              attempt.toolStarts.delete(chunk.toolCallId);
              if (!skipped) onToolElapsed(attempt.userMessageId, chunk.toolCallId, Math.max(0, performance.now() - start));
            }
          }
          controller.enqueue(chunk);
        },
      }),
    );
  }
}

function unverifiedNotice(t: ReturnType<typeof useCopy>) {
  return t("无法核实这次回复。", "This reply could not be verified.");
}

function AnswerText({text, move}: {text: string; move?: ReturnType<typeof verifiedLines>[number]["move"]}) {
  const index = move ? text.indexOf(move.text) : -1;
  if (!move || index < 0) return text;
  return <>{text.slice(0, index)}<strong className="mx-assistant-answer-move whitespace-nowrap font-semibold data-[tone=gain]:text-gain data-[tone=loss]:text-loss" data-tone={move.tone}>{move.text}</strong>{
    text.slice(index + move.text.length)
  }</>;
}

const VerifiedLines = memo(function VerifiedLines({ lines, showRecord = false }: { lines: ReturnType<typeof verifiedLines>; showRecord?: boolean }) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  return lines.map((line, i) => {
    const text = readableDates(line.text, locale, timeZone);
    const source = line.evidence ? <EvidenceLink evidence={line.evidence} observation={line.text} /> : <span className={readingSourceClass}>{sourceLabel(null, t)}</span>;
    const tail = text.match(locale === "zh" ? /[^\s。，、；！？：]{1,6}[。，、；！？：.!?]*$/u : /\S{1,24}$/u)?.[0] ?? "";
    const moveIndex = line.move ? text.indexOf(line.move.text) : -1;
    const split = text.length - tail.length;
    const joinedAt = line.move && moveIndex >= 0 && moveIndex < split && moveIndex + line.move.text.length > split ? moveIndex : split;
    return <Fragment key={i}>
      <p className="mx-reading-line">
        <AnswerText text={text.slice(0, joinedAt)} move={line.move} />
        <span className="mx-assistant-source-tail inline-flex max-w-full flex-wrap items-baseline gap-x-1.5 gap-y-1 [&_.mx-reading-source]:ms-0 [&_.mx-reading-source]:min-w-0 [&_.mx-reading-source]:max-w-full [&_.mx-reading-source]:text-start [&_.mx-reading-source]:whitespace-normal [&_.mx-reading-source]:wrap-anywhere">
          {joinedAt < text.length && (
            <span className="min-w-0 max-w-full">
              <AnswerText text={text.slice(joinedAt)} move={line.move} />
            </span>
          )}
          {" "}
          {source}
        </span>
      </p>
      {showRecord && i === 0 && line.evidence?.source === "market" &&
        <PriceRecord evidence={line.evidence} text={text} />}
    </Fragment>;
  });
});

const verifiedCache = new WeakMap<UIMessage["parts"], Map<string, ReturnType<typeof verifiedLines>>>();
function verifyMessage(message: UIMessage, locale: ReturnType<typeof useLocale>["locale"], timeZone: string, interrupted: boolean) {
  let byLocale = verifiedCache.get(message.parts);
  if (!byLocale) {
    byLocale = new Map();
    verifiedCache.set(message.parts, byLocale);
  }
  const key = [locale, timeZone, interrupted].join("/");
  const cached = byLocale.get(key);
  if (cached) return cached;
  const lines = (interrupted ? verifiedInterruptedLines : verifiedLines)(message, locale, timeZone);
  byLocale.set(key, lines);
  return lines;
}

function WorkStepItems({ steps, durations }: { steps: WorkStep[]; durations?: ReadonlyMap<string, number> }) {
  const { locale } = useLocale();
  const t = useCopy();
  return (
    <ol className={assistantStepListClass} role="list">
      {steps.map(step => {
        const duration = durations?.get(step.id);
        return (
          <ChainOfThoughtStep
            as="li"
            key={step.id}
            status={step.status}
            icon={<WorkStepIcon status={step.status} />}
            label={step.label}
            description={step.detail || undefined}
            meta={
              <span className={assistantStepStatusClass}>
                {stepStatusLabel(step.status, locale)}
                {duration !== undefined && " · " + number(duration / 1000, 1) + t(" 秒", " s")}
              </span>
            }
          />
        );
      })}
    </ol>
  );
}

function WorkStepsDisclosure({ steps, seconds, durations, children }: {
  steps: WorkStep[]; seconds?: number; durations?: ReadonlyMap<string, number>; children?: React.ReactNode;
}) {
  const t = useCopy();
  if (!steps.length) return null;
  const sources = [...new Set(steps.map(step => step.source).filter(Boolean))];
  return (
    <Disclosure className="mx-assistant-steps mb-[9px] text-[0.8125rem]/[inherit] text-muted-foreground motion-safe:[&_summary_svg]:transition-transform motion-safe:[&_summary_svg]:duration-150 motion-safe:[&_summary_svg]:ease-[cubic-bezier(0.23,1,0.32,1)] [&[open]_summary_svg]:[transform:rotate(90deg)]">
      <summary className="relative -my-[8px] flex min-h-[40px] w-fit list-none items-center gap-1 font-normal text-muted-foreground before:content-none hover:text-link pointer-coarse:my-0 pointer-coarse:min-h-[44px]" tabIndex={0}><ChevronRight size={16} aria-hidden="true" />{
        [t("工作过程", "Work steps"), sources.join(t("、", ", ")), seconds === undefined ? "" : seconds + t(" 秒", " s")].filter(Boolean).join(" · ")
      }</summary>
      {children ?? <WorkStepItems steps={steps} durations={durations} />}
    </Disclosure>
  );
}

function readingSelectionKey(card: RoleCard) {
  return hashKey([card.context, card.origin?.research]);
}

type EditedOrigin = Pick<TurnRecord, "requestContext" | "turnContext" | "card">;
type HandoffBinding = { card: RoleCard; sentFrom?: string; selectionAtSend?: string };
type ToolDurations = Map<string, ReadonlyMap<string, number>>;
type FailedToolCalls = Map<string, ReadonlySet<string>>;
type ConversationVersion = { messages: UIMessage[]; store: TurnStore; elapsed: Record<string, number>; toolDurations: ToolDurations; failedToolCalls: FailedToolCalls };
type Branches = { userId: string; versions: ConversationVersion[]; selected: number; live?: ConversationVersion };
type ParkedDraft = { text: string; card: HandoffBinding | null; origin: EditedOrigin | null };
type RetainedThread = ConversationVersion & {
  id: string; sequence: number; draft: string; bound: HandoffBinding | null;
  origin: EditedOrigin | null; editId?: string; branches: Branches | null; parkedDraft?: ParkedDraft;
};

function newThread(id: string, sequence: number, messages: UIMessage[] = []): RetainedThread {
  return { id, sequence, messages, draft: "", bound: null, origin: null, store: INITIAL_TURN_STORE, elapsed: {}, toolDurations: new Map(), failedToolCalls: new Map(), branches: null };
}

function restoreApproval(thread: RetainedThread, timeZone: string) {
  if (!needsApproval(thread.messages.at(-1))) return null;
  const user = thread.messages.findLast(message => message.role === "user");
  const turnContext = user && extractTurnContext(user);
  const prompt = user?.parts.filter(part => part.type === "text").map(part => part.text).join("\n");
  if (!user || !turnContext?.snapshotId || !prompt || thread.store.turns[user.id]) return null;
  const requestContext = { ...object(object(user.metadata).turnContext), snapshotId: turnContext.snapshotId, timezone: timeZone };
  const attempt: AttemptState = {
    id: 0, userMessageId: user.id, sawFinish: true, sawAbort: false, draftRevision: 0, stopped: false,
    snapshotId: turnContext.snapshotId, requestContext, toolStarts: new Map(), verifyingStep: INITIAL_SERVER_VERIFYING_STEP,
  };
  const store = beginTurnAttempt(thread.store, {
    userMessageId: user.id, attemptId: attempt.id, prompt, requestContext, turnContext, card: null,
  });
  return { attempt, store };
}
type SidebarProps = { checking: boolean; page: string; scopeLabel: string; composerRef: (node: HTMLTextAreaElement | null) => void };

function Thread({ page, scopeLabel, checking, composerRef, initial, history, onHistory, onNew }: SidebarProps & {
  history: boolean; initial: RetainedThread; onHistory: (thread: RetainedThread) => void; onNew: (thread: RetainedThread) => void;
}) {
  const t = useCopy();
  const { timeZone, locale } = useLocale();
  const params = useSearchParams();
  const search = params.toString();
  const route = page + "?" + search;
  const { open, chatReady: ready, pending, model, close, pageCard, handoff, pageContext } = useAssistant();
  const phone = useBreakpoint("phone");
  const openRecord = useAssistantRecordNavigation();
  const [draft, setDraft] = useState(initial.draft);
  const [handoffBinding, setHandoffBinding] = useState(initial.bound);
  const [editedOrigin, setEditedOrigin] = useState(initial.origin);
  const [editing, setEditing] = useState(initial.editId);
  const [branches, setBranches] = useState(initial.branches);
  const [restoredApproval] = useState(() => restoreApproval(initial, timeZone));
  const [turnStore, setTurnStore] = useState(restoredApproval?.store ?? initial.store);
  const historyButton = useRef<HTMLElement>(null);
  const textareaElement = useRef<HTMLTextAreaElement | null>(null);
  const wasHistory = useRef({ history, sequence: handoff?.sequence });
  const turnStoreRef = useRef(restoredApproval?.store ?? initial.store);
  const nextAttemptRef = useRef(0);
  const draftRevision = useRef(0);
  const stopPressed = useRef(false);
  const [toolDurations, setToolDurations] = useState(initial.toolDurations);
  const [failedToolCalls, setFailedToolCalls] = useState(initial.failedToolCalls);
  const [serverVerifyingTurns, setServerVerifyingTurns] = useState<Record<string, boolean>>({});
  const [transport] = useState(
    () =>
      new TurnTrackingTransport(
        (userId, callId, elapsedMs) => {
          setToolDurations(current => {
            const next = new Map(current);
            const steps = new Map(next.get(userId));
            steps.set(callId, elapsedMs);
            next.set(userId, steps);
            return next;
          });
        },
        (userId, callId) => {
          setFailedToolCalls(current => {
            const existing = current.get(userId);
            if (existing?.has(callId)) return current;
            const next = new Map(current);
            const updated = new Set(existing);
            updated.add(callId);
            next.set(userId, updated);
            return next;
          });
        },
        (userId, verifying) => {
          setServerVerifyingTurns(current => {
            if (Boolean(current[userId]) === verifying) return current;
            if (!verifying) {
              const next = { ...current };
              delete next[userId];
              return next;
            }
            return { ...current, [userId]: true };
          });
        },
      ),
  );
  const waitingApproval = useRef<AttemptState | null>(restoredApproval?.attempt ?? null);
  const restoredFromStopRef = useRef<{ text: string; userMessageId: string } | null>(null);
  const [terminalAnnouncement, setTerminalAnnouncement] = useState<AnnouncementSignal | null>(null);
  const [completedAttempts, setCompletedAttempts] = useState<Record<string, number>>({});
  const [reservedHeights, setReservedHeights] = useState<Record<string, number>>({});
  const [settleHold, setSettleHold] = useState(false);
  const [retryHandoffHold, setRetryHandoffHold] = useState(false);
  const userScrolledUpRef = useRef(false);
  const lastScrollTopRef = useRef(0);
  const streamingFollowEligibleRef = useRef(false);
  const retryPauseFollowRef = useRef(false);
  const statusNodesRef = useRef<Map<string, HTMLElement>>(new Map());
  const turnArticleNodesRef = useRef<Map<string, HTMLElement>>(new Map());
  const turnBodyNodesRef = useRef<Map<string, HTMLElement>>(new Map());
  const pendingSettleAnchorRef = useRef<ReadingAnchorSnapshot | "bottom" | null>(null);
  const pendingRetryFocusRef = useRef<string | null>(null);
  const focusedStatusTurnRef = useRef<string | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const inputId = useId();
  const [elapsed, setElapsed] = useState(initial.elapsed);
  const [seen, setSeen] = useState(initial.sequence);
  const [parkedDraft, setParkedDraft] = useState(initial.parkedDraft);
  const client = useQueryClient();

  const readTranscriptScroll = useCallback((viewport: HTMLElement) => {
    const bottom = Math.max(0, viewport.scrollHeight - viewport.clientHeight);
    const top = viewport.scrollTop;
    if (bottom - top <= 2) {
      userScrolledUpRef.current = false;
      retryPauseFollowRef.current = false;
    } else if (top < Math.min(lastScrollTopRef.current, bottom) - 1) {
      userScrolledUpRef.current = true;
    }
    lastScrollTopRef.current = top;
    return bottom;
  }, []);

  const followTranscript = useCallback((viewport: HTMLElement) => {
    const bottom = readTranscriptScroll(viewport);
    if (!userScrolledUpRef.current && !retryPauseFollowRef.current && bottom - viewport.scrollTop > 1) {
      viewport.scrollTop = bottom;
      lastScrollTopRef.current = viewport.scrollTop;
    }
  }, [readTranscriptScroll]);

  function preserveTurnBeforeSettle(turnId: string, hasBlocks = false) {
    const viewport = scroller.current;
    const bottom = viewport ? readTranscriptScroll(viewport) : 0;
    const turnBody = turnBodyNodesRef.current.get(turnId);
    const measuredHeight = turnBody
      ? Math.ceil(turnBody.getBoundingClientRect().height || turnBody.offsetHeight)
      : 0;
    streamingFollowEligibleRef.current = false;
    retryPauseFollowRef.current = false;
    setRetryHandoffHold(false);
    setSettleHold(true);
    if (measuredHeight > 0) {
      setReservedHeights(current =>
        current[turnId] === measuredHeight ? current : { ...current, [turnId]: measuredHeight },
      );
    }
    pendingSettleAnchorRef.current = hasBlocks && viewport && bottom > 2 && bottom - viewport.scrollTop <= 2
      ? "bottom" : captureReadingAnchor(viewport, turnId, turnArticleNodesRef.current.get(turnId));
  }

  const setComposerNode = useCallback((node: HTMLTextAreaElement | null) => {
    textareaElement.current = node;
    composerRef(node);
  }, [composerRef]);

  const chat = useChat({
    throttle: 16,
    id: initial.id,
    messages: initial.messages,
    transport,
    onError: err => transport.recordError(err.message),
    sendAutomaticallyWhen: ({messages}) => {
      const attempt = waitingApproval.current;
      if (!ready || pending || !attempt || !lastAssistantMessageIsCompleteWithApprovalResponses({messages})) return false;
      waitingApproval.current = null;
      setServerVerifyingTurns(current => {
        if (!(attempt.userMessageId in current)) return current;
        const next = { ...current };
        delete next[attempt.userMessageId];
        return next;
      });
      transport.resumeAttempt(attempt);
      return true;
    },
    onFinish: ({ messages: completed, isAbort, isError, isDisconnect, finishReason }) => {
      const attempt = transport.finishAttempt();
      if (!attempt) return;
      if (attempt.recoveredMessages) setMessages(attempt.recoveredMessages);
      const assistantMessage = assistantMessageForUserTurn(attempt.recoveredMessages ?? completed, attempt.userMessageId);
      const outcome = readTurnOutcome(assistantMessage);
      if (!outcome && !isAbort && !isError && attempt.sawFinish && needsApproval(assistantMessage)) {
        waitingApproval.current = attempt;
        return;
      }
      preserveTurnBeforeSettle(attempt.userMessageId, hasAnswerBlocks(assistantMessage));
      const duration = attemptDuration(attempt);
      setElapsed(current => ({ ...current, [attempt.userMessageId]: duration }));
      const settled = settleTurnAttempt(turnStoreRef.current, {
        attemptId: attempt.id,
        assistantMessage,
        isAbort,
        isDisconnect,
        isError,
        sawFinish: attempt.sawFinish,
        sawAbort: attempt.sawAbort,
        finishReason,
        errorCode: attempt.errorCode,
        snapshotId: attempt.snapshotId,
        locale,
        timeZone,
      });
      turnStoreRef.current = settled.store;
      setTurnStore(settled.store);
      if (settled.announcement?.kind === "completed") {
        setCompletedAttempts(current => ({ ...current, [attempt.userMessageId]: attempt.id }));
      }
      if (settled.announcement && (settled.announcement.kind === "completed" || outcome)) {
        void client.invalidateQueries({ queryKey: ["assistant-conversations"] });
      }
      if (settled.announcement && ready) {
        setTerminalAnnouncement({
          attemptId: attempt.id,
          phaseKey: `terminal:${settled.announcement.kind}`,
          text: turnOutcomeText(outcome, t) || turnAnnouncementText(settled.announcement, t),
        });
      }
    },
  });

  const runtime = useAISDKRuntime(chat, { joinStrategy: "concat-content" });
  const { messages, setMessages, sendMessage, stop, status, clearError } = chat;
  const awaitingApproval = needsApproval(messages.at(-1)) && Boolean(turnStore.active);
  const settling = status === "submitted" || status === "streaming";
  const busy = Boolean(turnStore.active) || awaitingApproval;
  const streamBusy = busy || settling;
  const activeAttemptId = turnStore.active?.attemptId ?? null;
  const activeUserMessageId = turnStore.active?.userMessageId ?? null;
  const activeAssistant = activeUserMessageId ? assistantMessageForUserTurn(messages, activeUserMessageId) : null;
  const activeSteps = useMemo(
    () =>
      activeUserMessageId
        ? extractWorkSteps(
            activeAssistant,
            true,
            locale,
            timeZone,
            failedToolCalls.get(activeUserMessageId),
          )
        : [],
    [activeAssistant, activeUserMessageId, failedToolCalls, locale, timeZone],
  );
  const activeTurnPhase = useMemo(
    () =>
      activeUserMessageId
        ? resolveTurnPhase({
            streaming: true,
            steps: activeSteps,
            awaitingApproval: needsApproval(activeAssistant),
            verifying: hasVerifiableAnswerProgress(
              activeAssistant,
              locale,
              timeZone,
              Boolean(serverVerifyingTurns[activeUserMessageId]),
            ),
            locale,
          })
        : null,
    [activeAssistant, activeSteps, activeUserMessageId, locale, serverVerifyingTurns, timeZone],
  );
  const liveAnnouncementSignal = selectLiveAnnouncementSignal({
    ready,
    activeAttemptId,
    activePhase: activeTurnPhase,
    terminal: terminalAnnouncement,
  });
  useEffect(() => () => {
    transport.stopAttempt();
    transport.finishAttempt();
    void stop();
  }, [stop, transport]);
  useEffect(() => { if (!ready) void stop(); }, [ready, stop]);
  useEffect(() => {
    const viewport = scroller.current;
    if (!viewport) return;
    lastScrollTopRef.current = viewport.scrollTop;
    const onScroll = () => { readTranscriptScroll(viewport); };
    viewport.addEventListener("scroll", onScroll, { passive: true });
    return () => viewport.removeEventListener("scroll", onScroll);
  }, [readTranscriptScroll]);
  const settledReservedKey = Object.keys(reservedHeights)
    .filter(id => turnStore.turns[id]?.status !== "streaming")
    .join(",");
  const shouldReleaseHandoff = settleHold && !turnStore.active;
  const isStreamingFollowEligible = Boolean(turnStore.active) && !settleHold && !retryHandoffHold;
  useLayoutEffect(() => {
    const viewport = scroller.current;
    if (!viewport || initial.messages.length === 0) return;
    if (viewport.scrollHeight > viewport.clientHeight + 1) {
      viewport.scrollTop = viewport.scrollHeight;
      lastScrollTopRef.current = viewport.scrollTop;
    }
  }, [initial.messages.length]);
  useEffect(() => {
    if (!retryHandoffHold) return;
    const frame = requestAnimationFrame(() => setRetryHandoffHold(false));
    return () => cancelAnimationFrame(frame);
  }, [retryHandoffHold]);
  useEffect(() => {
    if (!isStreamingFollowEligible) return;
    const viewport = scroller.current;
    if (!viewport || typeof ResizeObserver === "undefined") return;
    const followIfOverflowing = () => {
      if (streamingFollowEligibleRef.current) followTranscript(viewport);
    };
    const observer = new ResizeObserver(followIfOverflowing);
    observer.observe(viewport);
    for (const child of Array.from(viewport.children)) {
      observer.observe(child);
    }
    const contentObserver = new MutationObserver(followIfOverflowing);
    contentObserver.observe(viewport, { childList: true, characterData: true, subtree: true });
    return () => {
      contentObserver.disconnect();
      observer.disconnect();
    };
  }, [followTranscript, isStreamingFollowEligible, messages.length]);
  useEffect(() => {
    if (!settledReservedKey && !shouldReleaseHandoff) return;
    const releaseIds = settledReservedKey ? settledReservedKey.split(",") : [];
    const reducedMotion =
      typeof window !== "undefined" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const release = async () => {
      const anchorTurnId = releaseIds[0];
      if (anchorTurnId) {
        pendingSettleAnchorRef.current = captureReadingAnchor(
          scroller.current,
          anchorTurnId,
          turnArticleNodesRef.current.get(anchorTurnId),
        );
      }
      const gate = window as unknown as { armed?: boolean; releaseReading?: () => void; };
      const viewport = scroller.current;
      if (gate.armed && anchorTurnId && viewport && viewport.scrollHeight > viewport.clientHeight + 40 &&
          pendingSettleAnchorRef.current && pendingSettleAnchorRef.current !== "bottom") {
        gate.armed = false;
        await new Promise<void>(resolve => { gate.releaseReading = resolve; });
      }
      if (releaseIds.length > 0) {
        setReservedHeights(current => {
          let changed = false;
          const next = { ...current };
          for (const id of releaseIds) {
            if (id in next) {
              delete next[id];
              changed = true;
            }
          }
          return changed ? next : current;
        });
      }
      if (shouldReleaseHandoff) {
        setSettleHold(false);
      }
    };
    if (reducedMotion) {
      const frame = requestAnimationFrame(release);
      return () => cancelAnimationFrame(frame);
    }
    const timer = window.setTimeout(release, 220);
    return () => window.clearTimeout(timer);
  }, [settledReservedKey, shouldReleaseHandoff]);
  useLayoutEffect(() => {
    streamingFollowEligibleRef.current = isStreamingFollowEligible;
    const anchor = pendingSettleAnchorRef.current;
    if (anchor) {
      if (anchor === "bottom") {
        if (scroller.current) followTranscript(scroller.current);
      } else {
        restoreReadingAnchor(scroller.current, anchor);
      }
      pendingSettleAnchorRef.current = null;
      if (scroller.current) lastScrollTopRef.current = scroller.current.scrollTop;
    } else if (isStreamingFollowEligible && scroller.current) {
      followTranscript(scroller.current);
    }
    let retryFocusDone = false;
    if (pendingRetryFocusRef.current) {
      const targetId = pendingRetryFocusRef.current;
      const statusNode = statusNodesRef.current.get(targetId);
      if (statusNode) {
        pendingRetryFocusRef.current = null;
        handoffRetryFocus(statusNode, textareaElement.current, scroller.current);
        if (scroller.current) readTranscriptScroll(scroller.current);
        retryFocusDone = true;
      } else if (turnStore.active?.userMessageId !== targetId) {
        pendingRetryFocusRef.current = null;
        focusAssistantControl(textareaElement.current);
        retryFocusDone = true;
      } else {
        focusAssistantControl(textareaElement.current);
      }
    }
    if (retryFocusDone) return;
    if (focusedStatusTurnRef.current && turnStore.active?.userMessageId !== focusedStatusTurnRef.current) {
      focusedStatusTurnRef.current = null;
      handoffCompletedStatusFocus(true, textareaElement.current);
    }
  }, [followTranscript, readTranscriptScroll, turnStore, messages, reservedHeights, isStreamingFollowEligible]);
  useEffect(() => {
    if (open && wasHistory.current.history && !history && wasHistory.current.sequence === handoff?.sequence) {
      if (!focusAssistantControl(historyButton.current)) {
        requestAnimationFrame(() => focusAssistantControl(historyButton.current));
      }
    }
    wasHistory.current = { history, sequence: handoff?.sequence };
  }, [open, history, handoff?.sequence]);


  const liveSelection = pageCard && handoffBinding && pageCard.role === handoffBinding.card.role &&
    (pageCard.origin?.page ?? page) === (handoffBinding.card.origin?.page ?? page) ? readingSelectionKey(pageCard) : undefined;
  if (handoff && seen !== handoff.sequence) {
    setSeen(handoff.sequence);
    if (draft.trim()) {
      setParkedDraft({ text: draft, card: handoffBinding, origin: editedOrigin });
    }
    setDraft(handoff.draft);
    setHandoffBinding({ card: handoff.card });
    setEditedOrigin(null);
    setEditing(undefined);
  } else if (handoffBinding?.sentFrom && (
    !open || handoffBinding.sentFrom !== route || (liveSelection && liveSelection !== handoffBinding.selectionAtSend)
  )) {
    setHandoffBinding(null);
  }

  const technical = page === "research" && pageContext?.lens === "technical";
  const technicalQuestions = [
    t("最近哪些交易日波动最大？", "Which recent trading sessions moved most?"),
    t("与同行相比如何？", "How did peers perform?"),
    t("我的成本线在哪？", "Where is my cost basis?"),
  ];
  const card: RoleCard = editedOrigin?.card ?? handoffBinding?.card ?? pageCard ?? {
    role: "",
    title: technical ? t("关键时刻", "Key moments") : t("工作区解读", "Workspace reading"),
    object: technical ? pageContext?.ticker ?? scopeLabel : scopeLabel,
    questions: technical ? technicalQuestions : [
      t("最近有哪些变化？", "What has changed recently?"),
      t("哪些数据还不完整？", "Which data is incomplete?"),
      t("本期的主要变动是什么？", "What moved most this period?"),
    ],
  };
  const selection = pageContext?.page === page ? pageContext : undefined;
  const evidence = params.get("evidence");
  const marketCitation = Boolean(params.get("snapshotId")) && (evidence === "market_sector" || evidence === "global_map");
  const usePageForComposer = !handoffBinding && !editedOrigin && (
    Boolean(card.origin?.research?.indexId) ||
    (page === "sectors" && !marketCitation) ||
    (card.role === "habits" && selection?.observation?.kind === "decision")
  );
  const openingTarget = editedOrigin ?? resolveTurnTarget(card, page, search, timeZone, selection);
  const resolved = usePageForComposer ? resolveTurnTarget(null, page, search, timeZone, selection) : openingTarget;
  const composerContextLabel = formatTurnContext(resolved.turnContext, locale, timeZone) || scopeLabel;
  const readingPending = !editedOrigin && Boolean(card.pendingBinding);
  const sendingBlocked = !ready || pending || (!usePageForComposer && readingPending);

  function launchAttempt(params: {
    text: string;
    requestContext: Record<string, unknown>;
    turnContext: TurnContext;
    boundCard: RoleCard | null;
    replaceUserMessageId?: string;
    requestId?: string;
    frozenAssistant?: UIMessage | null;
  }) {
    clearError();
    const userMessageId = params.replaceUserMessageId ?? makeConversationId();
    const attemptId = ++nextAttemptRef.current;
    const requestId = params.requestId ?? makeConversationId();
    setToolDurations(current => {
      if (!current.has(userMessageId)) return current;
      const next = new Map(current);
      next.delete(userMessageId);
      return next;
    });
    setFailedToolCalls(current => {
      if (!current.has(userMessageId)) return current;
      const next = new Map(current);
      next.delete(userMessageId);
      return next;
    });
    setCompletedAttempts(current => {
      if (!(userMessageId in current)) return current;
      const next = { ...current };
      delete next[userMessageId];
      return next;
    });
    setServerVerifyingTurns(current => {
      if (!(userMessageId in current)) return current;
      const next = { ...current };
      delete next[userMessageId];
      return next;
    });
    if (!params.replaceUserMessageId) {
      const viewport = scroller.current;
      if (viewport) readTranscriptScroll(viewport);
      retryPauseFollowRef.current = false;
      streamingFollowEligibleRef.current = true;
      setRetryHandoffHold(false);
      setSettleHold(false);
      setReservedHeights({});
    }
    transport.startAttempt({
      requestContext: params.requestContext,
      id: attemptId,
      userMessageId,
      sawFinish: false,
      sawAbort: false,
      draftRevision: draftRevision.current,
      stopped: false,
    });
    const nextStore = beginTurnAttempt(turnStoreRef.current, {
      userMessageId,
      attemptId,
      requestId,
      prompt: params.text,
      requestContext: params.requestContext,
      turnContext: params.turnContext,
      card: params.boundCard,
      frozenAssistant: params.frozenAssistant,
    });
    turnStoreRef.current = nextStore;
    setTurnStore(nextStore);

    void sendMessage({
      id: userMessageId,
      ...(params.replaceUserMessageId ? { messageId: userMessageId } : {}),
      role: "user",
      parts: [{ type: "text", text: params.text }],
    }, { body: { context: params.requestContext, requestId } });
    return userMessageId;
  }

  const browsingBranch = branches !== null && branches.selected < branches.versions.length;

  function retainThread(): RetainedThread {
    return {
      id: initial.id, sequence: seen, draft, bound: handoffBinding, origin: editedOrigin,
      editId: editing, parkedDraft, messages, store: turnStoreRef.current, elapsed, toolDurations, failedToolCalls, branches,
    };
  }

  function fork(userId: string) {
    const version = { messages, store: turnStoreRef.current, elapsed, toolDurations, failedToolCalls };
    setBranches({
      userId,
      versions: branches?.userId === userId ? [...branches.versions, version] : [version],
      selected: branches?.userId === userId ? branches.versions.length + 1 : 1,
    });
  }

  function chooseBranch(selected: number) {
    if (!branches || streamBusy) return;
    const live = browsingBranch ? branches.live : { messages, store: turnStoreRef.current, elapsed, toolDurations, failedToolCalls };
    const version = branches.versions[selected] ?? live;
    if (!version || !live) return;
    setCompletedAttempts({});
    setReservedHeights({});
    setServerVerifyingTurns({});
    streamingFollowEligibleRef.current = false;
    retryPauseFollowRef.current = false;
    setRetryHandoffHold(false);
    setSettleHold(false);
    setMessages(version.messages);
    turnStoreRef.current = version.store;
    setTurnStore(version.store);
    setElapsed(version.elapsed);
    setToolDurations(version.toolDurations);
    setFailedToolCalls(version.failedToolCalls);
    setBranches({ ...branches, selected, live });
  }

  function send(value: string, target: EditedOrigin = resolved) {
    const text = value.trim();
    if (!text || streamBusy || browsingBranch || transport.hasAttempt() || sendingBlocked) return;
    if (editing) fork(editing);
    restoredFromStopRef.current = null;
    setDraft("");
    if (handoffBinding && !handoffBinding.sentFrom && !editedOrigin) {
      setHandoffBinding({
        ...handoffBinding, sentFrom: route, selectionAtSend: liveSelection ?? readingSelectionKey(handoffBinding.card),
      });
    }
    setEditedOrigin(null);
    setEditing(undefined);
    launchAttempt({
      text,
      replaceUserMessageId: editing,
      requestContext: target.requestContext,
      turnContext: target.turnContext,
      boundCard: target.card,
    });
    focusAssistantControl(textareaElement.current);
  }

  function handleStop() {
    const attempt = transport.stopAttempt() ?? waitingApproval.current;
    if (!attempt) return;
    waitingApproval.current = null;
    preserveTurnBeforeSettle(attempt.userMessageId);
    const duration = attemptDuration(attempt);
    setElapsed(current => ({ ...current, [attempt.userMessageId]: duration }));
    const active = turnStoreRef.current.active;
    if (active) {
      const currentAssistant = assistantMessageForUserTurn(messages, active.userMessageId);
      const stopped = stopTurnAttempt(turnStoreRef.current, active.attemptId, currentAssistant, attempt.snapshotId);
      const currentRecord = stopped.store.turns[active.userMessageId];
      turnStoreRef.current = stopped.store;
      setTurnStore(stopped.store);
      if (stopped.announcement) {
        setTerminalAnnouncement({
          attemptId: active.attemptId,
          phaseKey: "terminal:stopped",
          text: turnAnnouncementText(stopped.announcement, t),
        });
      }
      if (currentRecord && shouldRestoreDraftOnStop(draft, draftRevision.current !== attempt.draftRevision)) {
        setDraft(currentRecord.prompt);
        setEditedOrigin(currentRecord);
        restoredFromStopRef.current = { text: currentRecord.prompt, userMessageId: currentRecord.userMessageId };
      }
    }
    void stop();
    focusAssistantControl(textareaElement.current);
  }

  function retryTurn(record: TurnRecord, useCurrentData = false, currentTarget: EditedOrigin = record) {
    if (streamBusy || browsingBranch || transport.hasAttempt() || !ready || pending) return;
    if (
      restoredFromStopRef.current?.userMessageId === record.userMessageId &&
      restoredFromStopRef.current.text === draft
    ) {
      setDraft("");
      setEditedOrigin(null);
      restoredFromStopRef.current = null;
    }
    const lastUser = messages.findLast(message => message.role === "user");
    const replaceUserMessageId = !useCurrentData && (record.status === "completed" || lastUser?.id === record.userMessageId)
      ? record.userMessageId : undefined;
    if (replaceUserMessageId) {
      const measuredNode =
        turnBodyNodesRef.current.get(replaceUserMessageId) ??
        turnArticleNodesRef.current.get(replaceUserMessageId);
      const measuredHeight = measuredNode
        ? Math.ceil(measuredNode.getBoundingClientRect().height || measuredNode.offsetHeight)
        : 0;
      const viewport = scroller.current;
      streamingFollowEligibleRef.current = false;
      retryPauseFollowRef.current = viewport !== null && readTranscriptScroll(viewport) - viewport.scrollTop > 4;
      if (!retryPauseFollowRef.current) userScrolledUpRef.current = false;
      setSettleHold(false);
      setRetryHandoffHold(true);
      if (measuredHeight > 0) {
        setReservedHeights(current =>
          current[replaceUserMessageId] === measuredHeight
            ? current
            : { ...current, [replaceUserMessageId]: measuredHeight },
        );
      }
      pendingSettleAnchorRef.current = captureReadingAnchor(
        scroller.current,
        replaceUserMessageId,
        turnArticleNodesRef.current.get(replaceUserMessageId),
      );
    }
    if (record.status === "completed" && !useCurrentData) fork(record.userMessageId);
    const launchedId = launchAttempt({
      text: record.prompt,
      requestContext: useCurrentData ? withoutPublication(currentTarget.requestContext) : record.requestContext,
      turnContext: useCurrentData ? withoutPublication(currentTarget.turnContext) : record.turnContext,
      boundCard: useCurrentData ? null : record.card,
      replaceUserMessageId,
      requestId: retryRequestId(record, replaceUserMessageId),
      frozenAssistant: !useCurrentData && record.frozenAssistant &&
        (hasAnswerBlocks(record.frozenAssistant) || verifiedInterruptedLines(record.frozenAssistant, locale, timeZone).length)
        ? record.frozenAssistant : undefined,
    });
    pendingRetryFocusRef.current = launchedId;
  }

  function editTurnPrompt(record: TurnRecord) {
    if (streamBusy || browsingBranch) return;
    restoredFromStopRef.current = null;
    setDraft(record.prompt);
    setEditedOrigin(record);
    setEditing(record.userMessageId);
    focusAssistantControl(textareaElement.current);
  }

  const exchanges = useMemo(() => pairConversationTurns(messages), [messages]);
  return <AssistantRuntimeProvider runtime={runtime} config={AuiConfig({tools: Tools({toolkit: workToolkit})})}>
    <ThreadPrimitive.Root className={assistantThreadClass}>
    <div className={assistantHeadingClass}>
      <strong><span className={assistantSparkClass} aria-hidden="true">✦</span>{ASSISTANT_NAME}</strong>
      <div className="mx-assistant-header-actions flex items-center gap-1">
        <Button variant="ghost" size="icon" tabIndex={0} disabled={streamBusy} onClick={() => onNew(retainThread())} aria-label={t("新对话", "New conversation")}><SquarePen size={16} aria-hidden="true" /></Button>
        <Button variant="ghost" size="icon" tabIndex={0} ref={historyButton} disabled={streamBusy} onClick={() => onHistory(retainThread())} aria-label={t("历史对话", "Conversation history")}><HistoryIcon size={16} aria-hidden="true" /></Button>
        <Button variant="ghost" size="icon" tabIndex={0} data-assistant-dismiss onClick={close} aria-label={t("关闭侧栏", "Close sidebar")}><PanelRightClose className="mx-assistant-collapse dock-viewport:hidden" size={16} aria-hidden="true" /><X className="mx-assistant-sheet-close hidden dock-viewport:block" size={20} aria-hidden="true" /></Button>
      </div>
    </div>
    <ThreadPrimitive.ViewportProvider>
    <ThreadPrimitive.Viewport className={assistantTranscriptClass} ref={scroller} role="region" tabIndex={0}
      autoScroll={false} scrollToBottomOnInitialize={false}
      scrollToBottomOnRunStart={false} scrollToBottomOnThreadSwitch={false}
      aria-label={t("对话", "Conversation")}>
      {!messages.length && <div className="mx-assistant-opening px-0 py-1 leading-[1.57]"><CardTitle card={card} />{card.status && <p role="status" className={noteClass}>{card.status}</p>}<ReadingLines card={card} />
        <div className={questionsClass}>{card.questions.map(q => <button className={questionButtonClass} tabIndex={0} key={q} disabled={sendingBlocked || readingPending} onClick={() => send(q, openingTarget)}>{q}</button>)}</div>
      </div>}
      {exchanges.length > 0 && <ol className="mx-assistant-messages m-0 list-none p-0 [&>li+li]:[margin-block-start:24px]" role="list">
      {exchanges.map(exchange => {
        const retainedRecord = exchange.user ? turnStore.turns[exchange.user.id] : undefined;
        const storedContext = exchange.user ? extractTurnContext(exchange.user) : null;
        const storedRequest = object(object(exchange.user?.metadata).turnContext);
        const storedPrompt = exchange.user?.parts.filter(part => part.type === "text").map(part => part.text).join("\n");
        const storedOutcome = readTurnOutcome(exchange.assistant);
        const storedInterruption = storedOutcome === "interrupted" ? "stopped" : storedOutcome === "failed" ? "failed" : undefined;
        const expiredApproval = !retainedRecord && !storedOutcome && needsApproval(exchange.assistant);
        const record = retainedRecord ?? (exchange.user && storedPrompt && (storedContext || storedOutcome || expiredApproval) ? {
          userMessageId: exchange.user.id, attemptId: 0, prompt: storedPrompt,
          status: storedInterruption ?? (expiredApproval ? "failed" as const : "completed" as const),
          ...(expiredApproval && { errorCode: "assistant_approval_expired" }),
          ...(storedInterruption && { frozenAssistant: exchange.assistant }),
          requestContext: { ...storedRequest, timezone: timeZone },
          turnContext: storedContext ?? {}, card: null,
        } : undefined);
        const userContext = exchange.user
          ? (record?.turnContext ?? extractTurnContext(exchange.user))
          : null;
        const userContextLabel = userContext ? formatTurnContext(userContext, locale, timeZone) : "";
        const interrupted = record && isRetryableStatus(record.status) ? record.status : null;
        const streamingTurn = record?.status === "streaming";
        const effectiveAssistant = interrupted && !expiredApproval ? (record?.frozenAssistant ?? null) : (exchange.assistant ?? null);
        const workStepsSource = interrupted && !expiredApproval
          ? (record?.workStepsMessage ?? record?.frozenAssistant ?? null)
          : (exchange.assistant ?? null);
        const turnId = exchange.user?.id ?? exchange.id;
        const steps = extractWorkSteps(
          workStepsSource,
          Boolean(streamingTurn),
          locale,
          timeZone,
          failedToolCalls.get(turnId),
        );
        const stepStatusMap = new Map(steps.map(step => [step.id, step.status]));
        const turnPhase = resolveTurnPhase({
          streaming: Boolean(streamingTurn),
          steps,
          awaitingApproval: Boolean(streamingTurn && needsApproval(effectiveAssistant)),
          verifying: hasVerifiableAnswerProgress(
            effectiveAssistant,
            locale,
            timeZone,
            Boolean(serverVerifyingTurns[turnId]),
          ),
          locale,
        });
        const completedAttemptId = completedAttempts[turnId];
        const reservedHeight = reservedHeights[turnId];
        const durations = exchange.user && toolDurations.get(exchange.user.id);
        const blocks = answerBlocks(effectiveAssistant);
        const outcome = readTurnOutcome(effectiveAssistant);
        const blockStatus = outcome === "interrupted" && interrupted === "stopped" && !blocks.length
          ? undefined : outcome ?? (blocks.length && interrupted === "stopped" ? "interrupted" : undefined);
        const hasBlockReply = blocks.length > 0 || Boolean(outcome);
        const heldReply = streamingTurn && !hasBlockReply ? record.frozenAssistant : null;
        const heldBlocks = answerBlocks(heldReply);
        const verified = !hasBlockReply && !streamingTurn && !expiredApproval && effectiveAssistant
          ? verifyMessage(effectiveAssistant, locale, timeZone, Boolean(interrupted)) : [];
        const retained = heldReply && !heldBlocks.length ? verifyMessage(heldReply, locale, timeZone, true) : [];
        const hasAnswer = blocks.length > 0 || verified.length > 0;
        const firstCitation = blocks.find(block => block.citations.length)?.citations[0];
        const firstEvidence = firstCitation ? { ...firstCitation, [blockCitation]: true as const } : verified[0]?.evidence;
        const showAssistantTurn = Boolean(effectiveAssistant || record);
        const answerContext = record?.turnContext ?? resolved.turnContext;
        const followUps = answerContext.page === "research" && answerContext.lens === "technical"
          ? [t("之后的走势如何？", "What happened to the price afterwards?"), ...technicalQuestions.slice(1)]
          : (record?.card ?? card).questions.slice(0, 3);

        const branchPicker = branches && branches.userId === exchange.user?.id &&
          <div className="mx-assistant-branches flex items-center gap-1 text-[13px]/[inherit]" aria-label={t("回复分支", "Reply branches")} role="group">
            <Button size="icon" variant="ghost" tabIndex={0} disabled={streamBusy || branches.selected === 0} onClick={() => chooseBranch(branches.selected - 1)} aria-label={t("上一分支", "Previous branch")}><ChevronLeft size={16} aria-hidden="true" /></Button>
            <span>{branches.selected + 1}/{branches.versions.length + 1}</span>
            <Button size="icon" variant="ghost" tabIndex={0} disabled={streamBusy || !browsingBranch} onClick={() => chooseBranch(branches.selected + 1)} aria-label={t("下一分支", "Next branch")}><ChevronRight size={16} aria-hidden="true" /></Button>
          </div>;
        return <li key={exchange.id} data-exchange-id={turnId}>
          {exchange.user && (
            <article className="mx-assistant-turn mx-turn-user relative ms-auto flex w-fit max-w-[92%] flex-col items-end gap-[3px]" aria-label={t("你的消息", "Your message")}>
              <div className="mx-assistant-user-bubble max-w-full whitespace-pre-wrap rounded-[20px] border border-solid border-border bg-secondary px-3.5 py-mx-sm leading-[22px]">{exchange.user.parts.map((p, i) => p.type === "text" ? <p key={i}>{p.text}</p> : null)}</div>
              {userContextLabel && <span className="mx-assistant-turn-context text-[12px]/[14px] text-muted-foreground">{userContextLabel}</span>}
              {record && !browsingBranch && !interrupted && !streamingTurn && <Button variant="ghost" size="icon" tabIndex={0} className={editActionClass} disabled={streamBusy} onClick={() => editTurnPrompt(record)} aria-label={t("编辑问题", "Edit prompt")}><Pencil size={16} aria-hidden="true" /></Button>}
            </article>
          )}
          {showAssistantTurn && (
            <article
              ref={node => {
                if (node) turnArticleNodesRef.current.set(turnId, node);
                else turnArticleNodesRef.current.delete(turnId);
              }}
              aria-label={ASSISTANT_NAME}
              className={assistantTurnClass}
              data-turn-status={record?.status}
            >
              <div
                ref={node => {
                  if (node) turnBodyNodesRef.current.set(turnId, node);
                  else turnBodyNodesRef.current.delete(turnId);
                }}
                data-turn-body=""
                className={cn(assistantTurnBodyClass, streamingTurn && "min-h-18")}
                style={reservedHeight ? { minHeight: reservedHeight } : undefined}
              >
                {streamingTurn && turnPhase ? (
                  <>
                    <div
                      ref={node => {
                        if (node) statusNodesRef.current.set(turnId, node);
                        else statusNodesRef.current.delete(turnId);
                      }}
                      tabIndex={-1}
                      data-assistant-status=""
                      data-turn-phase={turnPhase.kind}
                      onFocus={() => { focusedStatusTurnRef.current = turnId; }}
                      onBlur={event => { if (event.relatedTarget && focusedStatusTurnRef.current === turnId) focusedStatusTurnRef.current = null; }}
                      className={assistantStatusClass}
                    >
                      {turnPhase.kind === "awaiting_approval" ? (
                        <>
                          <Circle size={16} className="shrink-0 text-muted-foreground" aria-hidden="true" />
                          <span>{turnPhase.label}</span>
                        </>
                      ) : (
                        <>
                          <Loader size={16} className="text-muted-foreground" />
                          <Shimmer as="span">{turnPhase.label}</Shimmer>
                        </>
                      )}
                    </div>
                    {effectiveAssistant && steps.length > 0 && (
                      <div className="mx-assistant-work text-[0.8125rem]/[inherit] text-muted-foreground">
                        <ChatWorkSteps
                          messageId={effectiveAssistant.id}
                          durations={durations}
                          stepStatuses={stepStatusMap}
                          live
                        />
                      </div>
                    )}
                    <VerifiedLines lines={retained} />
                  </>
                ) : interrupted && record ? (
                  <>
                    {!blockStatus && <p className={assistantTurnStatusClass}>
                      {turnStatusText(interrupted, record.errorCode, hasAnswer, t)}
                    </p>}
                    <WorkStepsDisclosure steps={steps} durations={durations} seconds={record ? elapsed[record.userMessageId] : undefined} />
                    {verified.length > 0 && <VerifiedLines lines={verified} />}
                  </>
                ) : (
                  <>
                    {expiredApproval && <p className={noteClass}>{turnStatusText("failed", "assistant_approval_expired", false, t)}</p>}
                    <WorkStepsDisclosure steps={steps} durations={durations} seconds={record ? elapsed[record.userMessageId] : undefined}>
                      {retainedRecord && effectiveAssistant ? <ChatWorkSteps messageId={effectiveAssistant.id} durations={durations} stepStatuses={stepStatusMap} /> : undefined}
                    </WorkStepsDisclosure>
                    {!hasBlockReply && (verified.length > 0 ? (
                      <div
                        key={completedAttemptId ?? "static"}
                        className={assistantAnswerClass}
                        data-answer-enter={completedAttemptId !== undefined ? "true" : undefined}
                      >
                        <VerifiedLines lines={verified} showRecord />
                      </div>
                    ) : (
                      <p className={noteClass}>{unverifiedNotice(t)}</p>
                    ))}
                  </>
                )}
                <VerifiedBlockReply blocks={hasBlockReply ? blocks : heldBlocks} status={turnOutcomeText(blockStatus, t)} />
                {streamingTurn ? null : interrupted && record ? (
                  <>
                    <div className={turnActionsClass}>
                      {["assistant_snapshot_missing", "assistant_approval_expired"].includes(record.errorCode ?? "") ? (
                        <button className={retryActionClass} type="button" tabIndex={0} disabled={streamBusy || !ready || pending}
                          onClick={() => retryTurn(record, true, expiredApproval && !storedContext ? resolved : record)}>
                          {t("按当前数据重试", "Retry with current data")}
                        </button>
                      ) : (
                        <>
                          <button className={retryActionClass} type="button" tabIndex={0} disabled={streamBusy || !ready || pending} onClick={() => retryTurn(record)}>
                            {t("重试", "Retry")}
                          </button>
                          <button className={retryActionClass} type="button" tabIndex={0} disabled={streamBusy} onClick={() => editTurnPrompt(record)}>
                            {t("编辑问题", "Edit prompt")}
                          </button>
                        </>
                      )}
                    </div>
                    {branchPicker}
                  </>
                ) : (
                  <>
                    <div className={turnActionsClass}>
                      {hasAnswer && <CopyButton variant="ghost" size="icon" tabIndex={0} iconOnly
                        label={t("复制回复", "Copy reply")} copiedLabel={t("已复制", "Copied")} failedLabel={t("无法复制回复", "Could not copy reply")}
                        value={(hasBlockReply
                          ? blocks.map(block => blockReplyText(block, locale, timeZone, t))
                          : verified.map(line => replyText(line, locale, timeZone, t))).join("\n")} />}
                      {record && <Button variant="ghost" size="icon" tabIndex={0} disabled={streamBusy || sendingBlocked || browsingBranch} onClick={() => retryTurn(record)} aria-label={t("重试", "Retry")}><RotateCw size={16} aria-hidden="true" /></Button>}
                      {branchPicker}
                      {firstEvidence && (() => {
                        const href = citationPreview(firstEvidence, locale, timeZone)?.href;
                        if (!href?.startsWith("/")) return null;
                        const target = phone ? phoneRecordHref(href) : href;
                        return <Link className="mx-assistant-show-on-page ms-auto inline-flex min-h-[40px] items-center px-2 py-0 text-[13px]/[inherit] text-muted-foreground hover:text-foreground hover:underline hover:underline-offset-[0.18em] pointer-coarse:min-h-[44px]" href={target}
                          onNavigate={() => openRecord(target)}>{t("在页面上显示", "Show on page")}</Link>;
                      })()}
                    </div>
                    {hasAnswer && exchange === exchanges.at(-1) && <div className={questionsClass}>
                      {followUps.map(question => <button className={questionButtonClass} type="button" tabIndex={0} key={question} disabled={streamBusy || sendingBlocked || browsingBranch} onClick={() => send(question, record ?? resolved)}>{question}</button>)}
                    </div>}
                  </>
                )}
              </div>
            </article>
          )}
        </li>;
      })}</ol>}
    </ThreadPrimitive.Viewport>
    <ThreadPrimitive.ScrollToBottom className={`mx-assistant-jump relative [margin-block-end:5px] [margin-block-start:-43px] inline-flex items-center gap-mx-xs self-center [&:disabled:not(:focus-visible)]:invisible ${questionClass}`} onClick={() => {
      userScrolledUpRef.current = false;
      retryPauseFollowRef.current = false;
      setRetryHandoffHold(false);
      focusTranscriptOnJump(scroller.current, pendingSettleAnchorRef);
    }}>
      <ArrowDown size={16} aria-hidden="true" />{t("跳到最新消息", "Jump to latest")}
    </ThreadPrimitive.ScrollToBottom>
    </ThreadPrimitive.ViewportProvider>
    <AssistantStatusAnnouncer signal={liveAnnouncementSignal} />
    <form className="mx-assistant-composer relative mx-[17px] mb-[18px] mt-0 grid flex-none gap-1 rounded-(--radius-popover) border border-solid border-border-strong bg-card px-mx-sm py-2 dock-viewport:mx-mx-sm dock-viewport:mb-mx-sm" onSubmit={event => {
      event.preventDefault();
      if ((event.nativeEvent as SubmitEvent).submitter?.hasAttribute("data-assistant-stop")) return;
      send(draft);
    }}>
      <span className="mx-assistant-scope inline-flex max-w-full items-center gap-mx-xs justify-self-start rounded-(--radius-control) bg-secondary px-3 py-[5px] text-[12px]/[18px] wrap-anywhere"><ChartNoAxesCombined className="flex-none" size={12} aria-hidden="true" />{
        checking ? t("正在检查连接…", "Checking connection…") : composerContextLabel
      }</span>
      <label htmlFor={inputId} className="sr-only">{t("消息", "Message")}</label>
      {parkedDraft && <Button variant="ghost" size="table" className="mx-assistant-restore-draft justify-self-start" onClick={() => {
        setParkedDraft(draft.trim() ? {text: draft, card: handoffBinding, origin: editedOrigin} : undefined);
        setDraft(parkedDraft.text);
        setHandoffBinding(parkedDraft.card);
        setEditedOrigin(parkedDraft.origin);
        setEditing(undefined);
        focusAssistantControl(textareaElement.current);
      }}>{t("恢复上一份草稿", "Restore previous draft")}</Button>}
      {editing && <div className="mx-assistant-edit-state flex items-center justify-between gap-1 text-[12px]/[inherit] text-muted-foreground">
        {t("编辑问题", "Editing message")}
        <Button variant="ghost" size="table" onClick={() => { setEditing(undefined); setEditedOrigin(null); }}>{t("取消编辑", "Cancel edit")}</Button>
      </div>}
      <div className={composerInputClass} data-value={draft}>
        <textarea className="field-sizing-content resize-none rounded-[4px] bg-transparent text-inherit caret-link placeholder:text-placeholder" id={inputId} ref={history ? null : setComposerNode} rows={1} name="message" value={draft}
          onChange={e => {
            draftRevision.current++;
            restoredFromStopRef.current = null;
            setDraft(e.target.value);
          }} maxLength={16000}
          placeholder={t("给 {name} 发消息…", "Message {name}…").replace("{name}", ASSISTANT_NAME)}
          onKeyDown={e => {
            if (e.key !== "Enter" || e.shiftKey || isImeComposing(e)) return;
            e.preventDefault();
            if (!streamBusy && !browsingBranch && !sendingBlocked && draft.trim()) e.currentTarget.form?.requestSubmit();
          }} />
      </div>
      <div className="mx-assistant-composer-tools flex items-center gap-1">
        <HoldingsPicker disabled={sendingBlocked || !open || history} onSelect={ticker => {
          draftRevision.current++;
          restoredFromStopRef.current = null;
          const field = textareaElement.current;
          const start = field?.selectionStart ?? draft.length;
          const end = field?.selectionEnd ?? start;
          const insert = (start && !/\s/.test(draft[start - 1]) ? " " : "") + "@" + ticker + " ";
          setDraft(draft.slice(0, start) + insert + draft.slice(end));
          focusAssistantControl(field);
          requestAnimationFrame(() => field?.setSelectionRange(start + insert.length, start + insert.length));
        }} />
        <span className="mx-assistant-current-model ms-auto flex min-w-0 items-center justify-end gap-1 text-[12px]/[inherit] wrap-anywhere text-muted-foreground" title={model ?? undefined}>{model ?? t("模型未报告", "Model unavailable")} {model && <ChevronDown className="shrink-0" size={16} aria-hidden="true" />}</span>
        <Button className="mx-assistant-send ms-1" type={busy ? "button" : "submit"} size="icon" tabIndex={0}
          disabled={!busy && (sendingBlocked || browsingBranch || streamBusy || !draft.trim())}
          data-assistant-stop={busy ? "" : undefined}
          onPointerDown={event => { if (event.isPrimary) stopPressed.current = busy; }}
          onPointerCancel={event => { if (event.isPrimary) stopPressed.current = false; }}
          onClick={event => {
            const releasingStop = event.detail > 0 && stopPressed.current;
            stopPressed.current = false;
            if (!busy && !releasingStop) return;
            event.preventDefault();
            if (busy) handleStop();
          }} aria-label={busy ? t("停止", "Stop") : t("发送", "Send")}>
          {busy ? <Square size={16} aria-hidden="true" fill="currentColor" /> : <ArrowUp size={18} aria-hidden="true" />}
        </Button>
      </div>
    </form>
    </ThreadPrimitive.Root>
  </AssistantRuntimeProvider>;
}

type HistoryConversation = components["schemas"]["AssistantConversation"];

function History({ select, back, removed, local }: {
  select: (id: string, messages: UIMessage[]) => void; back: () => void;
  removed: (id: string) => void; local: Map<string, RetainedThread>;
}) {
  const t = useCopy();
  const {locale, timeZone} = useLocale();
  const client = useQueryClient();
  const backButton = useRef<HTMLElement>(null);
  const [confirm, setConfirm] = useState<{ id: string; title: string } | null>(null);
  const [error, setError] = useState<"read" | "delete" | null>(null);
  const [busy, setBusy] = useState(false);
  const { chatReady: ready } = useAssistant();
  const conversations = useQuery({
    enabled: ready, queryKey: ["assistant-conversations"],
    queryFn: ({ signal }) => readApi<HistoryConversation[]>("/assistant/conversations", signal),
    retry: false,
  });
  const action = useRef<AbortController | null>(null);
  useEffect(() => { focusAssistantControl(backButton.current); }, []);
  useEffect(() => () => action.current?.abort(), [ready]);

  async function act(id: string, erase: boolean) {
    if (!ready || action.current) return;
    const controller = new AbortController();
    action.current = controller;
    const { signal } = controller;
    setBusy(true);
    setError(null);
    try {
      const path = "/assistant/conversations/" + encodeURIComponent(id);
      if (erase) {
        try {
          await api(path, { method: "DELETE", signal });
        } catch (error) {
          if (!(error instanceof ApiError && error.status === 404)) throw error;
        }
        if (signal.aborted) return;
        client.setQueryData<HistoryConversation[]>(["assistant-conversations"], rows => rows?.filter(row => row.id !== id));
        removed(id);
        setConfirm(null);
        focusAssistantControl(backButton.current);
        await client.invalidateQueries({ queryKey: ["assistant-conversations"] });
      } else {
        const messages = local.get(id)?.messages ?? (await readApi<{ messages: UIMessage[] }>(path, signal)).messages;
        if (!signal.aborted) select(id, messages);
      }
    } catch {
      if (!signal.aborted) setError(erase ? "delete" : "read");
    } finally {
      action.current = null;
      setBusy(false);
    }
  }

  const rows = conversations.data ?? [];
  const localRows = [...local.values()].filter(row => !rows.some(saved => saved.id === row.id)).map(row => {
    const firstPrompt = row.messages.find(message => message.role === "user")?.parts
      .filter(part => part.type === "text").map(part => part.text).join(" ");
    return {id: row.id, title: (row.draft.trim() || row.parkedDraft?.text || firstPrompt || "").slice(0, 100), updatedAt: ""};
  });
  return <>
    <div className={assistantHeadingClass}>
      <strong>{t("历史对话", "Conversation history")}</strong>
      <Button size="icon" variant="ghost" tabIndex={0} data-assistant-dismiss ref={backButton} onClick={back} aria-label={t("返回对话", "Back to conversation")}><X size={18} aria-hidden="true" /></Button>
    </div>
    <div className={assistantTranscriptClass} role="region" tabIndex={0} aria-label={t("历史对话", "Conversation history")}>
      {conversations.isPending && <p role="status">{t("正在加载对话…", "Loading conversations…")}</p>}
      {conversations.isError && <div className="mx-assistant-history-error grid justify-items-start gap-3">
        <p role="alert">{t("无法读取历史对话。", "Could not load conversations.")}</p>
        <Button variant="secondary" onClick={() => void conversations.refetch()}>{t("重试", "Retry")}</Button>
      </div>}
      {error === "read" && <p role="alert">{t("无法打开这段对话。", "Could not open this conversation.")}</p>}
      {conversations.isSuccess && !rows.length && !localRows.length && <p>{t("暂无已保存的对话。", "No saved conversations yet.")}</p>}
      {[...localRows, ...rows].map(row => {
        const title = row.title || t("对话", "Conversation");
        const activity = row.updatedAt && formatDateTime(row.updatedAt, locale, timeZone);
        const target = !row.title && activity ? title + " · " + activity : title;
        return <div className="mx-assistant-history flex items-center justify-between [border-bottom:1px_solid_var(--border)] [&_time]:block [&_time]:text-[12px]/[inherit] [&_time]:text-muted-foreground" key={row.id}>
          <Button className="min-w-0 grow basis-[0%] flex-col text-start wrap-anywhere" variant="ghost" tabIndex={0} disabled={busy} onClick={() => void act(row.id, false)}>
            <span>{title}</span>
            {row.updatedAt && <time dateTime={row.updatedAt}>{activity}</time>}
          </Button>
          <Button variant="ghost" size="icon" tabIndex={0} disabled={busy} onClick={() => { setError(null); setConfirm({id: row.id, title: target}); }}
            aria-label={t("删除对话", "Delete conversation") + " · " + target}><Trash size={16} aria-hidden="true" /></Button>
        </div>;
      })}
    </div>
    {confirm && <WorkspaceAlertDialog open title={t("删除对话", "Delete conversation")} onClose={() => setConfirm(null)} hideClose
      initialFocus={() => document.querySelector<HTMLElement>("[data-assistant-cancel-delete]")} preventDismiss={busy}>
      <AlertDialogDescription>{confirm.title}</AlertDialogDescription>
      {error === "delete" && <p role="alert">{t("无法删除这段对话。", "Could not delete this conversation.")}</p>}
      <div className="mx-assistant-delete-actions mt-4 flex items-center justify-end gap-2">
        <Button variant="secondary" data-assistant-cancel-delete disabled={busy} onClick={() => setConfirm(null)}>{t("取消", "Cancel")}</Button>
        <Button variant="destructive" loading={busy} onClick={() => void act(confirm.id, true)}>{t("删除", "Delete")}</Button>
      </div>
    </WorkspaceAlertDialog>}
  </>;
}

export default function AssistantSidebar(props: SidebarProps) {
  const { handoff } = useAssistant();
  const [initial, setInitial] = useState(() => newThread(makeConversationId(), 0));
  const [retained, setRetained] = useState(() => new Map<string, RetainedThread>());
  const [historyAt, setHistoryAt] = useState<number | null>(null);
  const sequence = handoff?.sequence ?? 0;
  const history = historyAt === sequence;
  const fresh = () => setInitial(newThread(makeConversationId(), sequence));
  function remember(thread: RetainedThread) {
    setRetained(previous => {
      const next = new Map(previous);
      if (thread.draft || thread.parkedDraft || thread.messages.length) next.set(thread.id, thread);
      else next.delete(thread.id);
      return next;
    });
  }
  useEffect(() => {
    const erased = () => {
      setRetained(new Map());
      setInitial(newThread(makeConversationId(), sequence));
      setHistoryAt(null);
    };
    window.addEventListener(conversationsErasedEvent, erased);
    return () => window.removeEventListener(conversationsErasedEvent, erased);
  }, [sequence]);
  return <>
    <div className={assistantThreadClass} hidden={history}><Thread key={initial.id} {...props} initial={initial} history={history}
      onNew={thread => { remember(thread); fresh(); }}
      onHistory={thread => { remember(thread); setHistoryAt(sequence); }} /></div>
    {history && <History back={() => setHistoryAt(null)} local={retained} select={(id, messages) => {
      if (id !== initial.id) setInitial({ ...(retained.get(id) ?? newThread(id, sequence, messages)), sequence });
      setHistoryAt(null);
    }} removed={id => {
      setRetained(previous => {
        const next = new Map(previous);
        next.delete(id);
        return next;
      });
      if (id === initial.id) fresh();
    }} />}
  </>;
}
