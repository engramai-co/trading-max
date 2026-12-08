import type { UIMessage } from "ai";
import type { Locale } from "@/components/locale-provider";
import { toolProgressLabel, type WorkStep } from "./work-steps";

export type TurnPhaseKind = "thinking" | "tool" | "awaiting_approval" | "verifying";

export type TurnPhase = {
  kind: TurnPhaseKind;
  key: string;
  label: string;
  announcement: string;
};

export type AnnouncedPhaseState = {
  attemptId: number;
  phaseKey: string;
} | null;

export function hasAssistantTextPart(message: UIMessage | null | undefined): boolean {
  if (!message) return false;
  return message.parts.some(part => part.type === "text");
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
  hasTextPart,
  locale,
}: {
  streaming: boolean;
  steps: readonly WorkStep[];
  awaitingApproval: boolean;
  hasTextPart: boolean;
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
    const label = formatRunningTools(running, locale);
    return {
      kind: "tool",
      key: `tool:${running[0].id}`,
      label,
      announcement: label,
    };
  }
  if (steps.length > 0 || hasTextPart) {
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
    key: "thinking",
    label,
    announcement: label,
  };
}

export function nextPhaseAnnouncement(
  previous: AnnouncedPhaseState,
  attemptId: number,
  phase: TurnPhase | null,
): { state: AnnouncedPhaseState; announcement: string | null } {
  if (!phase) return { state: previous, announcement: null };
  if (previous && previous.attemptId === attemptId && previous.phaseKey === phase.key) {
    return { state: previous, announcement: null };
  }
  return {
    state: { attemptId, phaseKey: phase.key },
    announcement: phase.announcement,
  };
}
