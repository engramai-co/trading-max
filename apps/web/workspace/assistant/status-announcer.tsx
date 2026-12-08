"use client";

import { useState } from "react";
import {
  nextLiveAnnouncement,
  type AnnouncementSignal,
  type LiveAnnouncementState,
} from "./turn-phase";

export function AssistantStatusAnnouncer({
  signal,
}: {
  signal: AnnouncementSignal | null;
}) {
  const [announced, setAnnounced] = useState<LiveAnnouncementState>(() =>
    nextLiveAnnouncement(null, signal),
  );
  const current = nextLiveAnnouncement(announced, signal);
  if (current !== announced) {
    setAnnounced(current);
  }
  return (
    <span
      data-assistant-announcement=""
      data-announcement-key={current ? `${current.attemptId}:${current.phaseKey}` : undefined}
      data-announcement-seq={current?.seq ?? 0}
    >
      <span className="sr-only" role="status" aria-atomic="true">
        {current ? <span key={current.seq}>{current.text}</span> : null}
      </span>
    </span>
  );
}
