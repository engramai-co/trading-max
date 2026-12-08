import type { UIMessage } from "ai";
import type { Locale } from "@/components/locale-provider";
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

function isToolPart(part: UIMessage["parts"][number]): boolean {
  return part.type === "dynamic-tool" || part.type.startsWith("tool-");
}

export function hasFinalAnswerText(message: UIMessage | null | undefined): boolean {
  if (!message) return false;
  let lastToolIndex = -1;
  for (let i = 0; i < message.parts.length; i++) {
    if (isToolPart(message.parts[i])) lastToolIndex = i;
  }
  for (let i = lastToolIndex + 1; i < message.parts.length; i++) {
    if (message.parts[i].type === "text") return true;
  }
  return false;
}

function formatRunningTools(running: readonly WorkStep[], locale: Locale): string {
  const primary = running[0];
  const base = toolProgressLabel(primary.label, locale);
  if (running.length <= 1) return base;
  const stem = base.endsWith("…") ? base.slice(0, -1) : base;
  return locale === "en"
    ? `${stem} (+${running.length - 1})…`
    : `${stem}等 ${running.length} 项…`;
}

export function resolveTurnPhase({
  streaming,
  steps,
  awaitingApproval,
  hasFinalText,
  locale,
}: {
  streaming: boolean;
  steps: readonly WorkStep[];
  awaitingApproval: boolean;
  hasFinalText: boolean;
  locale: Locale;
}): TurnPhase | null {
  if (!streaming) return null;
  if (awaitingApproval) {
    const label = locale === "en" ? "Awaiting confirmation" : "等待确认";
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
  if (hasFinalText) {
    const label = locale === "en" ? "Verifying sources…" : "核对来源…";
    return {
      kind: "verifying",
      key: "verifying",
      label,
      announcement: label,
    };
  }
  const label = locale === "en" ? "Thinking…" : "思考中…";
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
