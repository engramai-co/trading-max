import type { UIMessage } from "ai";
import type { Locale } from "@/components/locale-provider";
import { hasVerifiedReferenceProgress } from "./chat-reply";
import { toolProgressLabel, type WorkStep } from "./work-steps";

export type TurnPhaseKind = "thinking" | "tool" | "awaiting_approval" | "verifying";

export type TurnPhase = {
  kind: TurnPhaseKind;
  key: string;
  label: string;
  announcement: string | null;
};

export type AnnouncementSignal = {
  attemptId: number;
  phaseKey: string;
  text: string;
};

export type LiveAnnouncementState = {
  attemptId: number;
  phaseKey: string;
  text: string;
  seq: number;
} | null;

export type ServerVerifyingStepState = {
  verifying: boolean;
  hasTextInStep: boolean;
};

export const INITIAL_SERVER_VERIFYING_STEP: ServerVerifyingStepState = {
  verifying: false,
  hasTextInStep: false,
};

export function advanceServerVerifyingChunk(
  state: ServerVerifyingStepState,
  chunk: { type: string; delta?: unknown; data?: unknown },
): ServerVerifyingStepState {
  switch (chunk.type) {
    case "start":
    case "start-step":
    case "finish-step":
    case "finish":
    case "abort":
    case "tool-approval-request":
    case "tool-input-start":
    case "tool-input-available":
    case "tool-input-error":
    case "tool-output-available":
    case "tool-output-error":
    case "tool-output-denied":
      return INITIAL_SERVER_VERIFYING_STEP;
    case "text-delta":
      return typeof chunk.delta === "string" && chunk.delta.trim().length > 0
        ? { ...state, hasTextInStep: true }
        : state;
    case "data-assistant-phase": {
      const phase =
        chunk.data && typeof chunk.data === "object" && "phase" in chunk.data
          ? (chunk.data as { phase?: unknown }).phase
          : undefined;
      return phase === "verifying"
        ? { ...state, verifying: true }
        : { ...state, verifying: false };
    }
    case "message-metadata":
    case "data-conversation-saved":
      return state.hasTextInStep ? { ...state, verifying: true } : state;
    default:
      return state;
  }
}

function isToolPart(part: UIMessage["parts"][number]): boolean {
  return part.type === "dynamic-tool" || part.type.startsWith("tool-");
}

function hasPostToolNonEmptyText(message: UIMessage | null | undefined): boolean {
  if (!message) return false;
  let lastToolIndex = -1;
  for (let i = 0; i < message.parts.length; i++) {
    if (isToolPart(message.parts[i])) lastToolIndex = i;
  }
  let sawStepAfterTool = lastToolIndex < 0;
  for (let i = lastToolIndex + 1; i < message.parts.length; i++) {
    const part = message.parts[i];
    if (part.type === "step-start") {
      sawStepAfterTool = true;
      continue;
    }
    if (sawStepAfterTool && part.type === "text" && part.text.trim().length > 0) {
      return true;
    }
  }
  return false;
}

export function hasVerifiableAnswerProgress(
  message: UIMessage | null | undefined,
  locale: Locale = "en",
  timeZone = "Europe/London",
  serverVerifying = false,
): boolean {
  if (!message) return false;
  if (serverVerifying && hasPostToolNonEmptyText(message)) return true;
  return hasVerifiedReferenceProgress(message, locale, timeZone);
}

function formatRunningTools(running: readonly WorkStep[], locale: Locale): string {
  const primary = running[0];
  const base = toolProgressLabel(primary.label, locale);
  if (running.length <= 1) return base;
  const stem = base.endsWith("…") ? base.slice(0, -1) : base;
  return locale === "zh"
    ? `${stem}等 ${running.length} 项…`
    : `${stem} (+${running.length - 1})…`;
}

export function resolveTurnPhase({
  streaming,
  steps,
  awaitingApproval,
  verifying,
  locale,
}: {
  streaming: boolean;
  steps: readonly WorkStep[];
  awaitingApproval: boolean;
  verifying: boolean;
  locale: Locale;
}): TurnPhase | null {
  if (!streaming) return null;
  if (awaitingApproval) {
    const label = locale === "zh" ? "等待确认" : "Awaiting confirmation";
    return {
      kind: "awaiting_approval",
      key: "awaiting_approval",
      label,
      announcement: label,
    };
  }
  const running = steps.filter(step => step.status === "running");
  if (running.length > 0) {
    const primary = running[0];
    const spoken = toolProgressLabel(primary.label, locale);
    return {
      kind: "tool",
      key: `tool:${primary.id}`,
      label: formatRunningTools(running, locale),
      announcement: spoken,
    };
  }
  if (verifying) {
    const label = locale === "zh" ? "核对来源…" : "Verifying sources…";
    return {
      kind: "verifying",
      key: "verifying",
      label,
      announcement: label,
    };
  }
  const label = locale === "zh" ? "思考中…" : "Thinking…";
  return {
    kind: "thinking",
    key: steps.length > 0 ? "thinking:between-tools" : "thinking",
    label,
    announcement: steps.length > 0 ? null : label,
  };
}

export function phaseAnnouncementSignal(
  attemptId: number | null | undefined,
  phase: TurnPhase | null,
): AnnouncementSignal | null {
  if (attemptId === null || attemptId === undefined || !phase || !phase.announcement) return null;
  return {
    attemptId,
    phaseKey: phase.key,
    text: phase.announcement,
  };
}

export function selectLiveAnnouncementSignal({
  ready,
  activeAttemptId,
  activePhase,
  terminal,
}: {
  ready: boolean;
  activeAttemptId: number | null | undefined;
  activePhase: TurnPhase | null;
  terminal: AnnouncementSignal | null;
}): AnnouncementSignal | null {
  if (!ready) return null;
  if (activeAttemptId !== null && activeAttemptId !== undefined) {
    return phaseAnnouncementSignal(activeAttemptId, activePhase);
  }
  return terminal;
}

export function nextLiveAnnouncement(
  previous: LiveAnnouncementState,
  signal: AnnouncementSignal | null,
): LiveAnnouncementState {
  if (!signal || !signal.text) return previous;
  if (
    previous &&
    previous.attemptId === signal.attemptId &&
    previous.phaseKey === signal.phaseKey
  ) {
    return previous;
  }
  return {
    attemptId: signal.attemptId,
    phaseKey: signal.phaseKey,
    text: signal.text,
    seq: (previous?.seq ?? 0) + 1,
  };
}
