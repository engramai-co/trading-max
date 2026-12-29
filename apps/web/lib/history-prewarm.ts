import "server-only";
import { backendFetch, backendUrl } from "./backend";
import { webSessionsEnabled } from "./device-session-server";
import { readPreparedHistory } from "./history-server";
import type { HistorySelection } from "./portfolio/prepared";

const DEFAULTS: Array<Omit<HistorySelection, "runId">> = [
  { range: "3M", scope: "total" },
  { range: "1D", scope: "total" },
];

let started = false;

export function startHistoryPrewarm(intervalMs = 5_000) {
  if (started || webSessionsEnabled() || !backendUrl()) return;
  started = true;
  let warmed: string | null = null;
  let busy = false;
  const tick = async () => {
    if (busy) return;
    busy = true;
    try {
      const response = await backendFetch("/health");
      if (!response.ok) return;
      const runId = (await response.json() as { latestRunId?: string | null }).latestRunId;
      if (!runId || runId === warmed) return;
      for (const selection of DEFAULTS) await readPreparedHistory({ runId, ...selection });
      warmed = runId;
    } catch {} finally {
      busy = false;
    }
  };
  setInterval(tick, intervalMs).unref();
  void tick();
}
