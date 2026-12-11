"use client";

import {
  defineToolkit, MessagePrimitive, ThreadPrimitive, useAuiState, type ToolCallMessagePartProps,
} from "@assistant-ui/react";
import { Check, Circle, CircleAlert, CircleCheck } from "lucide-react";
import { createContext, useContext, useState } from "react";
import { ChainOfThoughtStep } from "@/components/ai-elements/chain-of-thought";
import { Loader } from "@/components/ai-elements/loader";
import { Button } from "@/components/ui/button";
import { useLocale } from "@/components/locale-provider";
import { number } from "../data";
import { useCopy } from "../foundation";
import { useAssistant } from "./context";
import { assistantStepListClass, assistantStepStatusClass } from "./sidebar-classes";
import {
  resolveToolStepStatus,
  stepStatusLabel,
  toolStepDetail,
  toolStepLabel,
  WORK_TOOL_NAMES,
  type WorkStepStatus,
} from "./work-steps";

export const workToolkit = defineToolkit(Object.fromEntries(WORK_TOOL_NAMES.map(name => [
  name,
  {type: "backend" as const, render: ToolStep},
])));

type WorkStepsContextValue = {
  durations?: ReadonlyMap<string, number>;
  stepStatuses?: ReadonlyMap<string, WorkStepStatus>;
  live: boolean;
};

const WorkStepsContext = createContext<WorkStepsContextValue>({ live: false });

export function WorkStepIcon({
  status,
  awaitingApproval = false,
}: {
  status: WorkStepStatus;
  awaitingApproval?: boolean;
}) {
  if (awaitingApproval || status === "awaiting_approval" || status === "skipped") {
    return <Circle size={16} className="shrink-0 text-muted-foreground" aria-hidden="true" />;
  }
  if (status === "running") {
    return <Loader size={16} className="text-muted-foreground" />;
  }
  if (status === "complete") {
    return <Check size={16} className="shrink-0 text-gain" aria-hidden="true" />;
  }
  if (status === "recovered") {
    return <CircleCheck size={16} className="shrink-0 text-gain" aria-hidden="true" />;
  }
  if (status === "confirmed") {
    return <CircleCheck size={16} className="shrink-0 text-muted-foreground" aria-hidden="true" />;
  }
  if (status === "failed") {
    return <CircleAlert size={16} className="shrink-0 text-destructive" aria-hidden="true" />;
  }
  if (status === "interrupted") {
    return <CircleAlert size={16} className="shrink-0 text-muted-foreground" aria-hidden="true" />;
  }
  return <CircleAlert size={16} className="shrink-0 text-muted-foreground" aria-hidden="true" />;
}

export function ChatWorkSteps({
  messageId,
  durations,
  stepStatuses,
  live = false,
}: {
  messageId: string;
  durations?: ReadonlyMap<string, number>;
  stepStatuses?: ReadonlyMap<string, WorkStepStatus>;
  live?: boolean;
}) {
  const index = useAuiState(state => state.thread.messages.findIndex(message => message.id === messageId));
  if (index < 0) return null;
  return <ol className={assistantStepListClass} role="list">
    <WorkStepsContext.Provider value={{ durations, stepStatuses, live }}>
      <ThreadPrimitive.MessageByIndex index={index} components={workMessageComponents} />
    </WorkStepsContext.Provider>
  </ol>;
}

const workMessageComponents = { AssistantMessage: WorkParts, UserMessage: () => null };
function WorkParts() {
  return <MessagePrimitive.Parts>{({part}) => part.type === "tool-call"
    ? part.toolUI ?? <ToolStep {...part} />
    : <></>}</MessagePrimitive.Parts>;
}

export function ToolStep({toolCallId, toolName, args, result, status, isError, timing, approval, respondToApproval}: ToolCallMessagePartProps) {
  const {locale, timeZone} = useLocale();
  const { durations, stepStatuses, live } = useContext(WorkStepsContext);
  const t = useCopy();
  const detail = toolStepDetail(args, result, locale, timeZone);
  const awaitingApproval = Boolean(approval && approval.approved === undefined && !approval.resolution);
  const approvalDecision = approval?.resolution
    ? "closed"
    : approval?.approved === true
      ? "approved"
      : approval?.approved === false
        ? "declined"
        : undefined;
  const ownStatus = resolveToolStepStatus({
    partState: status.type,
    isError,
    output: result,
    streaming: status.type === "running",
    awaitingApproval,
    approvalDecision,
  });
  const mappedStatus = stepStatuses?.get(toolCallId);
  const state: WorkStepStatus = mappedStatus === "skipped" ||
    (ownStatus === "complete" && (mappedStatus === "recovered" || mappedStatus === "interrupted"))
    ? mappedStatus
    : ownStatus;
  const duration = !awaitingApproval && state !== "running" && state !== "awaiting_approval" && state !== "skipped"
    ? timing?.completedAt != null ? Math.max(0, timing.completedAt - timing.startedAt) : durations?.get(toolCallId)
    : undefined;

  return (
    <ChainOfThoughtStep
      as="li"
      status={state}
      shimmer={!awaitingApproval && state === "running"}
      animate={live}
      icon={<WorkStepIcon status={state} awaitingApproval={awaitingApproval} />}
      label={toolStepLabel(toolName, locale, result)}
      description={detail || undefined}
      meta={
        <span className={assistantStepStatusClass}>
          {stepStatusLabel(state, locale)}
          {duration !== undefined && " · " + number(duration / 1000, 1) + t(" 秒", " s")}
        </span>
      }
    >
      {awaitingApproval && approval
        ? <ToolConfirmation title={approval.prompt || t("确认运行工具", "Confirm tool run")} respond={respondToApproval} />
        : undefined}
    </ChainOfThoughtStep>
  );
}

function ToolConfirmation({title, respond}: {title: string; respond: ToolCallMessagePartProps["respondToApproval"]}) {
  const t = useCopy();
  const {chatReady: ready, pending: checking} = useAssistant();
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  async function answer(approved: boolean) {
    setPending(true);
    setFailed(false);
    try { await respond({approved}); }
    catch { setFailed(true); }
    finally { setPending(false); }
  }
  return <div className="mx-assistant-tool-confirm min-w-0 [&_button]:mr-1 [&_button]:mt-1">
    <p>{title}</p>
    <Button variant="secondary" disabled={pending || checking || !ready} onClick={() => void answer(false)}>{t("拒绝", "Decline")}</Button>
    <Button disabled={pending || checking || !ready} onClick={() => void answer(true)}>{t("确认", "Confirm")}</Button>
    {failed && <p role="alert">{t("无法提交确认。", "Could not send your decision.")}</p>}
  </div>;
}
