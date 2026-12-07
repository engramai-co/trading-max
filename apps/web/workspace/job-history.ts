import type { RefreshJob } from "@/lib/types";

export type JobHistoryRow = { job: RefreshJob; repeats: number };

export function collapseRoutineRuns(jobs: RefreshJob[]): JobHistoryRow[] {
  const rows: JobHistoryRow[] = [];
  const latestSuccess = new Map<string, JobHistoryRow>();
  for (const job of jobs) {
    if (job.status !== "succeeded") {
      rows.push({ job, repeats: 0 });
      continue;
    }
    const kept = latestSuccess.get(job.scope);
    if (kept) {
      kept.repeats += 1;
      continue;
    }
    const row = { job, repeats: 0 };
    latestSuccess.set(job.scope, row);
    rows.push(row);
  }
  return rows;
}
