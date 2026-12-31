"use client";

import { toolbarClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import { Progress } from "@/components/ui/progress";
import { prerequisiteListClass } from "./read-styles";
import { WorkspaceSheet } from "./overlay";
import {
  ArrowRight,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  Clock,
  RotateCw,
} from "lucide-react";
import { useMutation, useQuery } from "@tanstack/react-query";
import Link from "./link";
import { useRef, useState } from "react";
import { useLocale } from "@/components/locale-provider";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  durationBetween,
  shortRunId,
  unresolvedScopeFailures,
} from "@/lib/health";
import type { HealthDetails, RefreshJob } from "@/lib/types";
import { formatDateTime } from "@/ui/formatters";
import { api, ApiError, jsonRequest, readApi } from "@/workspace/data";
import {
  Empty,
  Facts,
  Freshness,
  Notice,
  Panel,
  Pending,
  QueryError,
  QueryReadStatus,
  StatusMessage,
  Tag,
  useCopy,
} from "./foundation";
import { useOptionalAssistant } from "./assistant/context";
import { PageInspection } from "./assistant/inspection-entry";
import { useSearchParams } from "next/navigation";
import { collapseRoutineRuns } from "./job-history";
import { SelectPicker } from "./picker";
import { SettingsLoading } from "./settings-loading";

const activeCheckInterval = 5_000;
const idleCheckInterval = 30_000;

const statusDisclosureClass =
  "mx-health-disclosure mt-4 border-t border-t-border pt-3";
const diagnosticCodeClass =
  "mx-diagnostic-code block whitespace-pre-wrap wrap-anywhere text-[0.75rem] [max-inline-size:100%] leading-[1.6] text-foreground";
const statusAlertClass =
  "[&_[data-slot=alert]>div]:[min-inline-size:0] [&_[data-slot=alert]>div]:wrap-anywhere";
const statusMotionClass =
  "motion-reduce:[&_details[open]>:not(summary)]:animate-none";

const validScopes = new Set<RefreshJob["scope"]>([
  "all",
  "accounts",
  "research",
  "live",
  "intraday",
  "performance",
  "cfd",
]);

function activeTask(job: RefreshJob | null | undefined) {
  return job?.status === "queued" || job?.status === "running";
}

function parseScope(value: string | null | undefined): RefreshJob["scope"] {
  return value && validScopes.has(value as RefreshJob["scope"])
    ? (value as RefreshJob["scope"])
    : "all";
}

export function DataUpdates({
  active = true,
  externalJob = null,
  localWorkspace = false,
}: {
  active?: boolean;
  externalJob?: RefreshJob | null;
  localWorkspace?: boolean;
}) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const params = useSearchParams();
  const linkedScope = parseScope(params?.get("scope"));
  const [scope, setScope] = useState<RefreshJob["scope"]>(linkedScope);
  const [lastLinkedScope, setLastLinkedScope] = useState(params?.get("scope") ?? null);
  const currentParamScope = params?.get("scope") ?? null;
  if (lastLinkedScope !== currentParamScope) {
    setLastLinkedScope(currentParamScope);
    if (currentParamScope) setScope(parseScope(currentParamScope));
  }
  const assistantReady = useOptionalAssistant()?.ready ?? false;
  const linkedJob = params?.get("job") ?? null;
  const [selected, setSelected] = useState<string | null>(linkedJob);
  const [lastLinkedJob, setLastLinkedJob] = useState(linkedJob);
  if (lastLinkedJob !== linkedJob) {
    setLastLinkedJob(linkedJob);
    setSelected(linkedJob);
  }
  const [retainedJob, setRetainedJob] = useState<RefreshJob | null>(null);
  const [lastExternalJob, setLastExternalJob] = useState<RefreshJob | null>(null);
  if (externalJob && externalJob !== lastExternalJob) {
    setLastExternalJob(externalJob);
    setRetainedJob(externalJob);
    setSelected(externalJob.jobId);
  }
  const jobTrigger = useRef<HTMLElement | null>(null);
  const startTrigger = useRef<HTMLButtonElement>(null);
  const query = useQuery({
    queryKey: ["workspace-health"],
    enabled: active,
    queryFn: ({ signal }) => api<HealthDetails>("/health/details", { signal }),
    refetchInterval: ({ state }) => {
      const jobs = Array.isArray(state.data?.jobs) ? state.data.jobs : [];
      const queue = state.data?.health?.queue;
      const busy = Boolean(
        queue?.running ||
          queue?.queued ||
          state.data?.refresh?.activeJobId ||
          state.data?.health?.activeJobId ||
          jobs.some(activeTask) ||
          (selected === retainedJob?.jobId && activeTask(retainedJob)),
      );
      return busy ? activeCheckInterval : idleCheckInterval;
    },
    refetchOnWindowFocus: "always",
    retry: 1,
  });

  const [diagnosis, setDiagnosis] = useState<string | null>(null);
  const [filter, setFilter] = useState("all");
  const [everyRun, setEveryRun] = useState(false);
  const start = useMutation({
    mutationFn: () =>
      api<RefreshJob>(
        "/refresh",
        jsonRequest("POST", { scope, skipSync: false, tickers: [] }),
      ),
    onSuccess: (job) => {
      setRetainedJob(job);
      setSelected(job.jobId);
      void query.refetch({ cancelRefetch: false });
    },
  });

  const scopes = [
    { value: "all", label: t("账户、流水与研究", "Accounts, history & research") },
    { value: "accounts", label: t("账户与流水", "Accounts & history") },
    { value: "research", label: t("研究", "Research") },
    { value: "live", label: t("最新账户状态", "Latest account state") },
    { value: "intraday", label: t("日内走势", "Intraday history") },
    { value: "performance", label: t("收益与风险", "Performance") },
    { value: "cfd", label: t("CFD 复盘", "CFD review") },
  ];
  const scopeLabel = (value: string) =>
    scopes.find((item) => item.value === value)?.label ?? value;

  const data = query.data;
  const jobs = Array.isArray(data?.jobs) ? data.jobs : [];
  const errors = Array.isArray(data?.errors) ? data.errors : [];
  const latestRunId = data?.health?.latestRunId ?? null;
  const failures = unresolvedScopeFailures(data);
  const backendUnavailable = errors.some((error) => error.scope === "backend");
  const scheduleUnavailable =
    !data?.refresh ||
    backendUnavailable ||
    errors.some((error) => error.scope === "refresh");
  const jobsUnavailable =
    backendUnavailable || errors.some((error) => error.scope === "jobs");
  const activeJob =
    jobs.find(activeTask) ??
    (activeTask(data?.refresh?.latestJob) ? data?.refresh?.latestJob : null) ??
    (activeTask(retainedJob) ? retainedJob : null);
  const hasActiveJob = Boolean(
    activeJob ||
      (data?.health?.queue?.queued ?? 0) > 0 ||
      (data?.health?.queue?.running ?? 0) > 0 ||
      data?.refresh?.activeJobId ||
      data?.health?.activeJobId,
  );
  const activeCompletedStages =
    activeJob?.stages.filter(
      (stage) => stage.status === "succeeded" || stage.status === "skipped",
    ).length ?? 0;
  const awaitingFirstSync = Boolean(
    localWorkspace &&
      data &&
      errors.length === 0 &&
      data.health?.status === "degraded" &&
      data.health.latestRunId === null &&
      !hasActiveJob &&
      jobs.length === 0 &&
      !data.refresh?.latestJob &&
      !data.refresh?.latestFullJob &&
      !data.latestTerminalJobs?.length,
  );

  const listedJob =
    jobs.find((j) => j.jobId === selected) ??
    data?.latestTerminalJobs?.find((j) => j.jobId === selected) ??
    failures.find((j) => j.jobId === selected);
  const lookupTask = Boolean(selected) && !query.isPending && (!listedJob || jobsUnavailable);
  const task = useQuery({
    queryKey: ["workspace-health-task", selected],
    queryFn: ({ signal }) =>
      readApi<RefreshJob>(`/health/task?job=${encodeURIComponent(selected ?? "")}`, signal),
    enabled: lookupTask,
    refetchInterval: ({ state }) => {
      if (state.error instanceof ApiError && state.error.status === 404) return false;
      const previous = retainedJob?.jobId === selected ? retainedJob : null;
      return activeTask(state.data ?? previous) ? activeCheckInterval : false;
    },
    refetchOnWindowFocus: "always",
    retry: (count, error) =>
      count < 1 && !(error instanceof ApiError && error.status === 404),
  });
  const fetchedTask =
    task.data && task.data.jobId === selected && Array.isArray(task.data.stages)
      ? task.data
      : undefined;
  const availableJob = jobsUnavailable
    ? (fetchedTask ?? listedJob)
    : (listedJob ?? fetchedTask);
  if (availableJob && availableJob !== retainedJob) setRetainedJob(availableJob);
  const job = availableJob ?? (retainedJob?.jobId === selected ? retainedJob : null);
  const currentStage = job?.stages.find((stage) => stage.status === "running");
  const taskLoading = query.isPending || (task.isPending && task.fetchStatus !== "idle");
  const missingTask = selected !== null && !job && !taskLoading;
  const missingTaskMessage = missingTask
    ? t("引用的更新任务暂不可用", "Cited update task unavailable")
    : undefined;
  const completedStages =
    job?.stages.filter(
      (stage) => stage.status === "succeeded" || stage.status === "skipped",
    ).length ?? 0;
  const drawerStatus =
    missingTaskMessage ??
    (job &&
      [
        statusText(job.status, t),
        currentStage && stageText(currentStage.name, t),
        job.stages.length > 0 ? `${completedStages} / ${job.stages.length}` : null,
      ]
        .filter(Boolean)
        .join(" · "));

  function openJob(id: string, trigger: HTMLElement) {
    jobTrigger.current = trigger;
    setSelected(id);
  }

  function why(issue: string, label: string, location: string) {
    if (!assistantReady) return null;
    const key = location + issue;
    return (
      <div className="mx-inspection-anchor">
        <button
          type="button"
          className="mx-why"
          aria-expanded={diagnosis === key}
          onClick={() => setDiagnosis(diagnosis === key ? null : key)}
        >
          ✦ {t("为什么", "Why")}
        </button>
        {diagnosis === key && (
          <PageInspection
            role="diagnosis"
            object={label}
            snapshotId={latestRunId ?? undefined}
            anchored
            context={{ issue: "job", job: issue }}
            onClose={() => setDiagnosis(null)}
          />
        )}
      </div>
    );
  }

  const sectionTitle = t("更新数据", "Update data");
  if (!active && !data) return null;

  return (
    <div
      id="data-updates"
      className={[
        "mx-settings-updates flex flex-col gap-5 phone-viewport:gap-(--mx-space-section)",
        statusAlertClass,
        statusMotionClass,
      ].join(" ")}
    >
      <QueryReadStatus
        label={sectionTitle}
        failed={query.isError && !data}
        ready={Boolean(data) && !query.isError}
        error={query.error}
      />
      {query.isPending ? (
        <SettingsLoading section="updates" />
      ) : !data ? (
        <Panel title={sectionTitle}>
          <QueryError retry={query.refetch} error={query.error} />
        </Panel>
      ) : (
        <>
          {failures.length > 0 && (
            <Notice tone="warn">
              <div className={toolbarClass}>
                <span>
                  {t("需要检查的范围：", "Scopes needing attention: ")}
                  {failures.map((item) => scopeLabel(item.scope)).join(" · ")}
                </span>
                {failures.length === 1 ? (
                  <Button
                    variant="ghost"
                    onClick={(event) => openJob(failures[0].jobId, event.currentTarget)}
                  >
                    {t("查看原因", "View issue")}
                  </Button>
                ) : (
                  <div className="flex flex-wrap items-center gap-mx-xs">
                    {failures.map((item) => (
                      <Button
                        key={item.jobId}
                        variant="ghost"
                        className="max-w-full whitespace-normal"
                        onClick={(event) => openJob(item.jobId, event.currentTarget)}
                      >
                        {t("查看", "View ")}
                        {scopeLabel(item.scope)}
                      </Button>
                    ))}
                  </div>
                )}
              </div>
            </Notice>
          )}
          <div className="mx-health-grid grid grid-cols-2 gap-5 tablet-viewport:grid-cols-[minmax(0,1fr)] phone-viewport:gap-(--mx-space-section)">
            <Panel title={sectionTitle}>
              <div className="flex flex-col gap-mx-md">
                {awaitingFirstSync ? (
                  <>
                    <Notice>
                      {t(
                        "从账户连接开始；首次同步完成后再核对金额。",
                        "Start by connecting an account, then check balances after the first sync.",
                      )}
                    </Notice>
                    <div className="flex flex-wrap items-center gap-mx-md">
                      <Link
                        href="/settings?tab=accounts&onboarding=1"
                        data-slot="button"
                        className={buttonVariants()}
                      >
                        {t("继续设置账户", "Continue account setup")}
                      </Link>
                    </div>
                  </>
                ) : (
                  <>
                    <SelectPicker
                      label={t("更新范围", "Update scope")}
                      value={scope}
                      onChange={(v) => setScope(v as RefreshJob["scope"])}
                      options={scopes}
                      disabled={start.isPending || hasActiveJob}
                    />
                    {activeJob && (
                      <div className="flex flex-col gap-mx-sm">
                        <div className={toolbarClass}>
                          <span className="text-xs font-medium text-foreground">
                            {scopeLabel(activeJob.scope)}
                            {activeJob.stages.length > 0
                              ? ` · ${activeCompletedStages} / ${activeJob.stages.length}`
                              : ""}
                          </span>
                          <Button
                            type="button"
                            variant="ghost"
                            onClick={(event) => openJob(activeJob.jobId, event.currentTarget)}
                          >
                            {t("查看进度", "View progress")}
                          </Button>
                        </div>
                        {activeJob.stages.length > 0 && (
                          <Progress
                            value={activeCompletedStages}
                            max={activeJob.stages.length}
                            aria-label={t("当前更新进度", "Current update progress")}
                          />
                        )}
                      </div>
                    )}
                    {start.isError && (
                      <Notice tone="bad">
                        {start.error instanceof ApiError && start.error.status === 409
                          ? t(
                              "已有相关更新在排队或执行。请在更新记录中查看进度。",
                              "A related update is already queued or running. Open its task history to see progress.",
                            )
                          : t(
                              "任务未能提交。请检查账户连接后重试。",
                              "The task could not be submitted. Check your account connections and retry.",
                            )}
                      </Notice>
                    )}
                    {start.isSuccess && (
                      <Notice tone="good">
                        {t(
                          "任务已加入队列，可在更新记录中查看进度。",
                          "Task queued. Follow its progress in update history.",
                        )}
                      </Notice>
                    )}
                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        ref={startTrigger}
                        className="max-w-full whitespace-normal"
                        loading={start.isPending}
                        loadingLabel={t("正在开始…", "Starting…")}
                        disabled={backendUnavailable || hasActiveJob}
                        onClick={(event) => {
                          jobTrigger.current = event.currentTarget;
                          start.mutate();
                        }}
                      >
                        <RotateCw size={16} aria-hidden="true" />
                        {hasActiveJob
                          ? t("更新进行中", "Update in progress")
                          : t("开始更新", "Start update")}
                      </Button>
                      <Link
                        href="/settings?tab=automation"
                        data-slot="button"
                        className={buttonVariants({ variant: "ghost", className: "max-w-full phone-viewport:whitespace-normal" })}
                      >
                        {t("管理更新计划", "Manage schedule")}
                        <ArrowRight size={16} aria-hidden="true" />
                      </Link>
                    </div>
                  </>
                )}
              </div>
            </Panel>
            <Panel title={t("下一次自动更新", "Next scheduled updates")}>
              {scheduleUnavailable ? (
                <Notice tone="warn">
                  {t("暂时无法读取更新计划。", "Scheduled updates are temporarily unavailable.")}
                </Notice>
              ) : (
                <Facts
                  rows={(
                    [
                      [t("账户、流水与研究", "Accounts, history & research"), data.refresh?.nightly],
                      [t("日内采样", "Intraday sampling"), data.refresh?.intraday],
                      [t("账户状态", "Account state"), data.refresh?.live],
                      [t("收益与风险", "Performance"), data.refresh?.performance],
                      [t("研究", "Research"), data.refresh?.research],
                      [t("板块行情", "Sector quotes"), data.refresh?.sectors],
                    ] as const
                  ).map(([label, item]) => [
                    label,
                    !item ? (
                      "—"
                    ) : !item.enabled ? (
                      <span key={label} className="mx-muted">
                        {t("未启用", "Disabled")}
                      </span>
                    ) : item.nextRunAt ? (
                      formatDateTime(item.nextRunAt, locale, timeZone)
                    ) : (
                      "—"
                    ),
                  ])}
                />
              )}
              <Disclosure className={statusDisclosureClass}>
                <UpdateSummary>{t("更新范围说明", "What each schedule updates")}</UpdateSummary>
                <ul className={prerequisiteListClass}>
                  <li>
                    {t(
                      "账户状态与日内采样：在活动时段刷新余额、持仓并保存日内观测点。",
                      "Account state and intraday sampling: refresh balances and positions and record intraday readings during the active window.",
                    )}
                  </li>
                  <li>
                    {t(
                      "绩效：使用已核对的账户历史计算收益、回撤和风险。",
                      "Performance: calculate returns, drawdowns and risk from reconciled account history.",
                    )}
                  </li>
                  <li>
                    {t(
                      "研究、板块与每日对账：更新研究资料，在交易时段采集板块行情，并每日核对账户流水。",
                      "Research, sectors and daily reconciliation: update research, collect sector quotes during market hours and reconcile account transactions daily.",
                    )}
                  </li>
                </ul>
              </Disclosure>
            </Panel>
          </div>
          <Panel
            title={t("更新记录", "Update history")}
            action={
              jobsUnavailable ? undefined : (
                <SelectPicker
                  className="phone:w-[180px]"
                  aria-label={t("筛选任务状态", "Filter task status")}
                  value={filter}
                  onChange={(v) => setFilter(v ?? "all")}
                  options={[
                    { value: "all", label: t("全部状态", "All statuses") },
                    ...["queued", "running", "succeeded", "failed", "interrupted"].map((value) => ({
                      value,
                      label: statusText(value, t),
                    })),
                  ]}
                />
              )
            }
          >
            {jobsUnavailable ? (
              <Notice tone="warn">
                {t("暂时无法读取更新记录。", "Update history is temporarily unavailable.")}
              </Notice>
            ) : jobs.filter((j) => filter === "all" || j.status === filter).length ? (
              <>
                <div className="mt-5 phone-viewport:text-(length:--mx-text-body) phone-viewport:font-normal phone-viewport:leading-[1.5]">
                  {(filter === "all" && !everyRun
                    ? collapseRoutineRuns(jobs)
                    : jobs
                        .filter((j) => filter === "all" || j.status === filter)
                        .map((item) => ({ job: item, repeats: 0 }))
                  ).map(({ job: j, repeats }) => {
                    const row = (
                      <Button
                        variant="ghost"
                        className="mx-job-row w-full justify-start gap-4 rounded-none border-0 border-t border-border px-0 py-5 text-left font-normal leading-[inherit] whitespace-normal max-phone:gap-2.5"
                        key={j.jobId}
                        onClick={(event) => openJob(j.jobId, event.currentTarget)}
                      >
                        <span
                          className={
                            j.status === "failed" || j.status === "interrupted"
                              ? "text-warning"
                              : "text-foreground"
                          }
                        >
                          {j.status === "succeeded" ? (
                            <CircleCheck aria-hidden="true" size={20} />
                          ) : j.status === "failed" ? (
                            <CircleAlert aria-hidden="true" size={20} />
                          ) : (
                            <Clock aria-hidden="true" size={20} />
                          )}
                        </span>
                        <span className="flex min-w-0 flex-1 flex-col gap-2 wrap-break-word">
                          <strong className="text-[0.8125rem] font-[550]">
                            {scopeLabel(j.scope)}
                          </strong>
                          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
                            <Freshness date={j.createdAt} label="" />
                            {repeats > 0 && (
                              <small className="text-xs text-muted-foreground">
                                {locale === "zh"
                                  ? `更早 ${repeats} 次成功`
                                  : `${repeats} earlier successes`}
                              </small>
                            )}
                          </span>
                        </span>
                        <span className="text-xs text-muted-foreground tabular-nums max-phone:hidden">
                          {durationBetween(j.startedAt, j.finishedAt, locale)}
                        </span>
                        {j.status === "succeeded" ? (
                          <span className="sr-only">{statusText(j.status, t)}</span>
                        ) : (
                          <Tag tone={statusTone(j.status)}>{statusText(j.status, t)}</Tag>
                        )}
                        <ArrowRight aria-hidden="true" size={18} />
                      </Button>
                    );
                    return assistantReady && ["failed", "interrupted"].includes(j.status) ? (
                      <div className="mx-job-with-why" key={j.jobId}>
                        {row}
                        {why(j.jobId, scopeLabel(j.scope), "history:")}
                      </div>
                    ) : (
                      row
                    );
                  })}
                </div>
                {filter === "all" && jobs.some((j) => j.status === "succeeded") && (
                  <Button
                    variant="ghost"
                    className="mt-mx-sm"
                    onClick={() => setEveryRun((value) => !value)}
                  >
                    {everyRun
                      ? t("合并重复的成功记录", "Combine repeated successes")
                      : t("显示每一次更新", "Show every update")}
                  </Button>
                )}
              </>
            ) : (
              <Empty
                title={
                  jobs.length
                    ? t("没有符合筛选的任务", "No matching tasks")
                    : awaitingFirstSync
                      ? t("完成设置后才会有记录", "Update history starts after setup")
                      : t("暂无更新任务记录", "No update jobs recorded")
                }
              />
            )}
          </Panel>
        </>
      )}
      <WorkspaceSheet
        open={selected !== null}
        onClose={() => setSelected(null)}
        title={t("更新任务详情", "Update task details")}
        closeLabel={t("关闭任务详情", "Close task details")}
        finalFocus={() => {
          const trigger = jobTrigger.current;
          jobTrigger.current = null;
          if (trigger?.isConnected && !trigger.matches(":disabled, [aria-disabled=true]")) {
            return trigger;
          }
          const fallback = startTrigger.current;
          return fallback?.isConnected && !fallback.matches(":disabled, [aria-disabled=true]")
            ? fallback
            : true;
        }}
        width={520}
        className={[
          "mx-health-drawer",
          statusAlertClass,
          statusMotionClass,
          "[&_.tm-overlay-title]:[min-inline-size:0] [&_.tm-overlay-title]:wrap-anywhere",
          "[&_[data-slot=badge]]:[max-inline-size:100%] [&_[data-slot=badge]]:whitespace-normal",
          "[&_.mx-facts>div]:flex-wrap [&_.mx-facts>div]:gap-x-mx-md [&_.mx-facts>div]:gap-y-mx-xs",
          "[&_.mx-facts_:is(dt,dd)]:[min-inline-size:0] [&_.mx-facts_:is(dt,dd)]:wrap-anywhere",
        ].join(" ")}
      >
        <StatusMessage message={drawerStatus ?? undefined} />
        {selected !== null && !job && taskLoading && <Pending compact />}
        {missingTask && (
          <p data-cited-missing={linkedJob === selected ? "" : undefined}>
            {missingTaskMessage}
          </p>
        )}
        {job && (
          <div className="mx-health-drawer-body flex flex-col gap-mx-lg">
            <div className="flex flex-wrap items-center justify-between gap-mx-md">
              <h3 className="wrap-anywhere [min-inline-size:0]">{scopeLabel(job.scope)}</h3>
              <Tag tone={statusTone(job.status)}>{statusText(job.status, t)}</Tag>
            </div>
            <Facts
              rows={[
                [t("创建时间", "Created"), <Freshness key="created" date={job.createdAt} label="" />],
                [t("耗时", "Duration"), durationBetween(job.startedAt, job.finishedAt, locale)],
                [t("已发布快照", "Published snapshot"), shortRunId(job.snapshotRunId)],
              ]}
            />
            {job.error && (
              <TaskDiagnostic detail={job.error}>
                {t("更新任务出错。", "The update task reported an error.")}
              </TaskDiagnostic>
            )}
            {activeTask(job) && (
              <progress
                className="sr-only"
                aria-label={t("更新阶段进度", "Update stage progress")}
                max={job.stages.length || undefined}
                value={job.stages.length ? completedStages : undefined}
                aria-valuetext={
                  job.stages.length ? `${completedStages} / ${job.stages.length}` : undefined
                }
              />
            )}
            <ol className="mx-stage-list m-0 list-none p-0">
              {job.stages.map((stage, index) => (
                <li key={stage.name} className="flex gap-4 border-b border-border py-4">
                  <span
                    className={
                      "grid size-[30px] shrink-0 place-items-center rounded-full border text-xs " +
                      (stage.status === "succeeded"
                        ? "border-transparent bg-secondary text-foreground"
                        : "border-border text-muted-foreground")
                    }
                  >
                    {stage.status === "succeeded" ? (
                      <CircleCheck aria-hidden="true" size={20} />
                    ) : (
                      index + 1
                    )}
                  </span>
                  <div className="min-w-0 flex-1 text-xs">
                    <div className={toolbarClass}>
                      <strong className="min-w-0 wrap-break-word">
                        {stageText(stage.name, t)}
                      </strong>
                      <Tag tone={statusTone(stage.status)}>{statusText(stage.status, t)}</Tag>
                    </div>
                    {stage.startedAt && (
                      <p className="mt-2 text-muted-foreground tabular-nums">
                        {durationBetween(stage.startedAt, stage.finishedAt, locale)}
                      </p>
                    )}
                    {stage.error && (
                      <TaskDiagnostic detail={stage.error}>
                        {t("此阶段出错。", "This stage reported an error.")}
                      </TaskDiagnostic>
                    )}
                  </div>
                </li>
              ))}
            </ol>
            {!job.stages.length && (
              <Notice>
                {job.status !== "queued"
                  ? job.status === "running"
                    ? t(
                        "任务正在执行，尚无阶段进度。",
                        "The task is running; no stage progress has been reported yet.",
                      )
                    : t(
                        "本次任务没有留下阶段记录，请以上方任务状态和错误信息为准。",
                        "No stage details were recorded. Refer to the task status and any error above.",
                      )
                  : t(
                      "任务已排队，执行后将显示各阶段进度。",
                      "The task is queued. Stages appear when execution begins.",
                    )}
              </Notice>
            )}
            {(job.status === "failed" || job.status === "interrupted") && (
              <Button
                variant="secondary"
                className="h-auto py-2 whitespace-normal text-center"
                onClick={() => {
                  setScope(job.scope);
                  setSelected(null);
                }}
              >
                {t("使用相同范围重新准备更新", "Prepare another update with this scope")}
              </Button>
            )}
          </div>
        )}
      </WorkspaceSheet>
    </div>
  );
}

function UpdateSummary({ children }: { children: React.ReactNode }) {
  return (
    <summary
      className={[
        "mx-health-summary flex min-h-[40px] w-fit max-w-full cursor-pointer items-center gap-1 rounded-[var(--radius-control)] text-[0.75rem] text-foreground",
        "before:content-none hover:text-link pointer-coarse:min-h-[44px]",
        "focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-offset-2 focus-visible:outline-ring",
      ].join(" ")}
    >
      <ChevronRight
        size={14}
        aria-hidden="true"
        className="flex-none text-muted-foreground [details[open]>summary>&]:[transform:rotate(90deg)]"
      />
      <span className="min-w-0 [overflow-wrap:break-word]">{children}</span>
    </summary>
  );
}

function TaskDiagnostic({ detail, children }: { detail: string; children: React.ReactNode }) {
  const t = useCopy();
  return (
    <Notice tone="warn">
      {children}
      <Disclosure>
        <UpdateSummary>{t("技术详情", "Technical details")}</UpdateSummary>
        <code className={diagnosticCodeClass}>{detail}</code>
      </Disclosure>
    </Notice>
  );
}

function stageText(name: string, t: (zh: string, en: string) => string) {
  const labels: Record<string, string> = {
    "broker.sync": t("读取券商账户与流水", "Read broker accounts and history"),
    "accounts.snapshot": t("核对账户余额与持仓", "Reconcile balances and holdings"),
    "reference.security_master": t("识别代码与市场分类", "Identify tickers and market classifications"),
    "portfolio.lookthrough": t("展开基金底层持仓", "Resolve fund look-through"),
    "accounts.diluted_cost": t("计算持仓摊薄成本", "Calculate diluted holding cost"),
    "accounts.policy": t("分析账户配置", "Analyse account allocation"),
    "accounts.capital_recovery": t("核对现金回收", "Reconcile recovered capital"),
    "accounts.intraday_nav": t("更新日内账户估值", "Update intraday account valuations"),
    "accounts.nav": t("更新账户价值历史", "Update account value history"),
    "accounts.cfd": t("整理 CFD 账本与复盘", "Build the CFD ledger and review"),
    "accounts.performance": t("计算账户收益与风险", "Calculate returns and risk"),
    "accounts.review": t("生成账户历史复盘", "Build historical account reviews"),
    "market.snapshot": t("读取市场行情", "Read market prices"),
    "research.taxonomy": t("整理研究分类", "Organise research classifications"),
    "research.technical": t("更新技术研究", "Update technical research"),
    "research.options": t("更新期权研究", "Update options research"),
    "research.adr": t("更新 ADR 研究", "Update ADR research"),
    "research.fundamentals": t("更新基本面研究", "Update fundamentals"),
    "research.financials": t("更新财务报表", "Update financial statements"),
    "research.analyst": t("更新分析师共识", "Update analyst consensus"),
    "research.valuation": t("更新估值模型", "Update valuation models"),
    "research.security_news": t("更新证券新闻", "Refresh security news"),
    "research.macro_calendar": t("更新宏观日历", "Refresh official macro calendars"),
    "research.earnings": t("更新盈利研究", "Update earnings research"),
    "snapshot.publish": t("发布完整数据快照", "Publish the completed snapshot"),
  };
  return labels[name] ?? t("更新数据", "Update data");
}

function statusTone(value: string) {
  return value === "succeeded"
    ? ("good" as const)
    : value === "failed" || value === "interrupted"
      ? ("bad" as const)
      : value === "running"
        ? ("warn" as const)
        : ("neutral" as const);
}

function statusText(value: string, t: (zh: string, en: string) => string) {
  return (
    {
      queued: t("排队中", "Queued"),
      running: t("执行中", "Running"),
      succeeded: t("已完成", "Complete"),
      failed: t("失败", "Failed"),
      interrupted: t("已中断", "Interrupted"),
      skipped: t("已跳过", "Skipped"),
    }[value] ?? value
  );
}
