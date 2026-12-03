"use client";

import { useLocale } from "@/components/locale-provider";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  compactRecordsClass,
  tableVariantsClass,
  wideTableClass,
} from "@/components/ui/table-styles";
import {
  formatAge,
  type DeploymentComponentRecord,
  type DeploymentVersionSummary,
  type HealthLocale,
} from "@/lib/health";
import type {
  HealthDetails,
  HealthWorker,
  QueueLaneHealth,
  SqliteRuntimeStatus,
  WorkerLaneHealth,
} from "@/lib/types";
import { formatDateTime } from "@/ui/formatters";
import { Panel, Tag, useCopy } from "./foundation";

type CopyFn = (zh: string, en: string) => string;

type WorkerLaneRow = {
  key: string;
  processWorkerId: string;
  pid: number | null;
  laneWorkerId: string;
  lane: string;
  status: string | null;
  healthy: boolean | null;
  heartbeatAgeSeconds: number | null;
  leaseSeconds: number | null;
};

type QueueLaneRow = {
  lane: string;
  queued: number | null;
  running: number | null;
  oldestQueuedAgeSeconds: number | null;
  reported: boolean;
};

const CANONICAL_LANES = ["main", "live", "analysis"] as const;
const LANE_ORDER: Record<string, number> = { main: 0, live: 1, analysis: 2 };

function shortCommit(commit: string | null | undefined): string | null {
  if (!commit) return null;
  return commit.length > 10 ? commit.slice(0, 7) : commit;
}

function componentTitle(item: DeploymentComponentRecord, t: CopyFn): string {
  if (item.kind === "web") return t("页面服务 (Web)", "Web");
  if (item.kind === "api") return t("接口服务 (API)", "API");
  return item.id;
}

function workerLabel(workerId: string, pid: number | null): string {
  return pid != null ? `${workerId} · PID ${pid}` : workerId;
}

function formatBuildStamp(
  buildTime: string | null,
  locale: HealthLocale,
  t: CopyFn,
): string {
  if (!buildTime) return t("未上报", "Not reported");
  const formatted = formatDateTime(buildTime, locale);
  return formatted === "—" ? buildTime : formatted;
}

function formatSqliteSummary(
  item: DeploymentComponentRecord,
  t: CopyFn,
): string {
  if (item.kind === "web") return "—";
  const sqlite: SqliteRuntimeStatus | null = item.sqlite;
  if (!sqlite) return t("未上报", "Not reported");
  return `${sqlite.version} · ${sqlite.sourceId}`;
}

function componentStatusBadge(item: DeploymentComponentRecord, t: CopyFn) {
  if (item.kind !== "worker") {
    return <Tag tone="good">{t("运行中", "Active")}</Tag>;
  }
  if (item.status === "stopped") {
    return <Tag tone="neutral">{t("已停止", "Stopped")}</Tag>;
  }
  if (item.healthy) {
    return <Tag tone="good">{t("正常", "Healthy")}</Tag>;
  }
  return <Tag tone="warn">{t("心跳超时", "Stale")}</Tag>;
}

function laneLabel(lane: string, t: CopyFn): string {
  if (lane === "main") return t("主队列 (main)", "Main");
  if (lane === "live") return t("实时队列 (live)", "Live");
  if (lane === "analysis") return t("分析队列 (analysis)", "Analysis");
  return lane;
}

function workerListFromDetails(details: HealthDetails): HealthWorker[] {
  const health = details.health;
  if (health?.workers && health.workers.length > 0) return health.workers;
  if (health?.worker) return [health.worker];
  if (details.readiness?.worker) return [details.readiness.worker];
  return [];
}

function collectWorkerLaneRows(details: HealthDetails): WorkerLaneRow[] {
  const workerList = workerListFromDetails(details);
  const rows: WorkerLaneRow[] = [];

  workerList.forEach((worker, workerIndex) => {
    const processId = worker.worker_id || `worker-${workerIndex + 1}`;
    const pid = worker.pid ?? null;

    if (worker.lanes && worker.lanes.length > 0) {
      const sortedLanes = [...worker.lanes].sort(
        (left: WorkerLaneHealth, right: WorkerLaneHealth) =>
          (LANE_ORDER[left.lane] ?? 99) - (LANE_ORDER[right.lane] ?? 99) ||
          left.worker_id.localeCompare(right.worker_id),
      );
      for (const lane of sortedLanes) {
        rows.push({
          key: `${workerIndex}:${processId}:${pid ?? "nopid"}:${lane.worker_id}:${lane.lane}`,
          processWorkerId: processId,
          pid,
          laneWorkerId: lane.worker_id || processId,
          lane: lane.lane,
          status: lane.status ?? null,
          healthy: typeof lane.healthy === "boolean" ? lane.healthy : null,
          heartbeatAgeSeconds: lane.age_seconds ?? null,
          leaseSeconds: lane.lease_seconds ?? worker.lease_seconds ?? null,
        });
      }
      return;
    }

    rows.push({
      key: `${workerIndex}:${processId}:${pid ?? "nopid"}:main`,
      processWorkerId: processId,
      pid,
      laneWorkerId: processId,
      lane: "main",
      status: worker.status ?? null,
      healthy: typeof worker.healthy === "boolean" ? worker.healthy : null,
      heartbeatAgeSeconds: worker.age_seconds ?? null,
      leaseSeconds: worker.lease_seconds ?? null,
    });
    if (worker.live_status != null) {
      rows.push({
        key: `${workerIndex}:${processId}:${pid ?? "nopid"}:live`,
        processWorkerId: processId,
        pid,
        laneWorkerId: `${processId}-live`,
        lane: "live",
        status: worker.live_status,
        healthy:
          typeof worker.live_healthy === "boolean" ? worker.live_healthy : null,
        heartbeatAgeSeconds: null,
        leaseSeconds: worker.lease_seconds ?? null,
      });
    }
  });

  return rows;
}

function collectQueueLaneRows(details: HealthDetails): QueueLaneRow[] {
  const reported = details.health?.queueLanes;
  const queueMap = new Map<string, QueueLaneHealth>();
  if (Array.isArray(reported)) {
    for (const lane of reported) {
      queueMap.set(lane.lane, lane);
    }
  }

  const allLaneNames = [
    ...CANONICAL_LANES,
    ...[...queueMap.keys()].filter(
      (name) => !CANONICAL_LANES.includes(name as (typeof CANONICAL_LANES)[number]),
    ),
  ];

  return allLaneNames.map((lane) => {
    const queueLane = queueMap.get(lane);
    if (!queueLane) {
      return {
        lane,
        queued: null,
        running: null,
        oldestQueuedAgeSeconds: null,
        reported: false,
      };
    }
    return {
      lane,
      queued: queueLane.queued,
      running: queueLane.running,
      oldestQueuedAgeSeconds: queueLane.oldestQueuedAgeSeconds ?? null,
      reported: true,
    };
  });
}

function laneHeartbeatTag(
  healthy: boolean | null,
  status: string | null,
  t: CopyFn,
) {
  if (healthy === null) {
    return <Tag tone="neutral">{t("未上报", "Not reported")}</Tag>;
  }
  if (healthy) {
    return <Tag tone="good">{t("在线", "Live")}</Tag>;
  }
  if (status === "stopped") {
    return <Tag tone="neutral">{t("已停止", "Stopped")}</Tag>;
  }
  return <Tag tone="warn">{t("超时", "Stale")}</Tag>;
}

function versionStatusTag(versions: DeploymentVersionSummary, t: CopyFn) {
  if (versions.status === "mismatch") {
    return <Tag tone="warn">{t("版本不一致", "Version mismatch")}</Tag>;
  }
  if (versions.status === "settling") {
    return <Tag tone="neutral">{t("部署切换中", "Rolling update")}</Tag>;
  }
  if (versions.status === "matched") {
    return <Tag tone="good">{t("版本一致", "Versions match")}</Tag>;
  }
  return undefined;
}

function renderComponentVersionAndCommit(
  item: DeploymentComponentRecord,
  t: CopyFn,
) {
  const commit = shortCommit(item.gitCommit);
  const notReported = t("未上报", "Not reported");
  if (item.version === null && commit === null) {
    return <span className="font-mono text-muted-foreground">{notReported}</span>;
  }
  return (
    <div className="flex flex-wrap items-center gap-mx-xs">
      <span className="font-mono tabular-nums text-foreground">
        {item.version ?? notReported}
      </span>
      <span
        className="font-mono tabular-nums text-muted-foreground"
        title={item.gitCommit ?? undefined}
      >
        {commit ?? notReported}
      </span>
    </div>
  );
}

function formatCompactVersionAndCommit(
  item: DeploymentComponentRecord,
  t: CopyFn,
): string {
  const commit = shortCommit(item.gitCommit);
  const notReported = t("未上报", "Not reported");
  if (item.version === null && commit === null) return notReported;
  return `${item.version ?? notReported} · ${commit ?? notReported}`;
}

export function HealthRuntimePanel({
  details,
  versions,
}: {
  details: HealthDetails;
  versions: DeploymentVersionSummary;
}) {
  const { locale } = useLocale();
  const t = useCopy();
  const displayLocale: HealthLocale = locale === "zh" ? "zh" : "en";
  const workerLaneRows = collectWorkerLaneRows(details);
  const queueLaneRows = collectQueueLaneRows(details);
  const showQueueLanes = Boolean(
    details.health?.queueLanes?.length ||
      details.health?.queue ||
      details.health?.worker ||
      details.health?.workers?.length ||
      details.readiness?.worker,
  );

  return (
    <Panel
      title={t("运行版本与队列", "Runtime versions and lanes")}
      action={versionStatusTag(versions, t)}
    >
      <div className="flex flex-col gap-mx-lg">
        {versions.components.length > 0 && (
          <div className={tableVariantsClass}>
            <Table
              label={t("运行组件版本", "Running component versions")}
              containerProps={{ className: wideTableClass }}
            >
              <TableHeader>
                <TableRow>
                  <TableHead scope="col">{t("组件", "Component")}</TableHead>
                  <TableHead scope="col">{t("版本与提交", "Version & commit")}</TableHead>
                  <TableHead scope="col">{t("构建时间", "Built")}</TableHead>
                  <TableHead scope="col">SQLite</TableHead>
                  <TableHead scope="col">{t("租约与状态", "Lease & status")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {versions.components.map((item, index) => (
                  <TableRow key={`${item.kind}:${item.id}:${item.pid ?? index}`}>
                    <TableHead scope="row" className="font-medium text-foreground">
                      <div className="flex flex-wrap items-baseline gap-mx-xs">
                        <span>{componentTitle(item, t)}</span>
                        {item.kind === "worker" && item.pid != null && (
                          <span className="font-mono text-xs font-normal text-muted-foreground tabular-nums">
                            PID {item.pid}
                          </span>
                        )}
                      </div>
                    </TableHead>
                    <TableCell>{renderComponentVersionAndCommit(item, t)}</TableCell>
                    <TableCell className="tabular-nums text-muted-foreground">
                      {formatBuildStamp(item.buildTime, displayLocale, t)}
                    </TableCell>
                    <TableCell className="max-w-xs wrap-anywhere font-mono text-muted-foreground">
                      {formatSqliteSummary(item, t)}
                    </TableCell>
                    <TableCell>
                      <div className="flex flex-wrap items-center gap-mx-xs">
                        {componentStatusBadge(item, t)}
                        {item.kind === "worker" && (
                          <span className="tabular-nums text-muted-foreground">
                            {item.leaseSeconds != null
                              ? t("租约 {s} 秒", "Lease {s}s").replace(
                                  "{s}",
                                  String(item.leaseSeconds),
                                )
                              : t("租约未上报", "Lease not reported")}
                          </span>
                        )}
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <div className={compactRecordsClass}>
              {versions.components.map((item, index) => (
                <dl key={`${item.kind}:${item.id}:${item.pid ?? index}`}>
                  <div>
                    <dt>{t("组件", "Component")}</dt>
                    <dd className="font-medium text-foreground">
                      {item.kind === "worker"
                        ? workerLabel(componentTitle(item, t), item.pid ?? null)
                        : componentTitle(item, t)}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("版本与提交", "Version & commit")}</dt>
                    <dd className="font-mono tabular-nums">
                      {formatCompactVersionAndCommit(item, t)}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("构建时间", "Built")}</dt>
                    <dd>{formatBuildStamp(item.buildTime, displayLocale, t)}</dd>
                  </div>
                  <div>
                    <dt>SQLite</dt>
                    <dd className="font-mono">{formatSqliteSummary(item, t)}</dd>
                  </div>
                  <div>
                    <dt>{t("租约与状态", "Lease & status")}</dt>
                    <dd className="flex flex-wrap items-center justify-end gap-mx-xs">
                      {componentStatusBadge(item, t)}
                      {item.kind === "worker" && (
                        <span>
                          {item.leaseSeconds != null
                            ? t("租约 {s} 秒", "Lease {s}s").replace(
                                "{s}",
                                String(item.leaseSeconds),
                              )
                            : t("租约未上报", "Lease not reported")}
                        </span>
                      )}
                    </dd>
                  </div>
                </dl>
              ))}
            </div>
          </div>
        )}

        {workerLaneRows.length > 0 && (
          <div className={tableVariantsClass}>
            <Table
              label={t("工作进程通道心跳", "Worker lane heartbeats")}
              containerProps={{ className: wideTableClass }}
            >
              <TableHeader>
                <TableRow>
                  <TableHead scope="col">{t("工作进程", "Worker")}</TableHead>
                  <TableHead scope="col">{t("通道", "Lane")}</TableHead>
                  <TableHead scope="col">{t("距上次心跳", "Heartbeat age")}</TableHead>
                  <TableHead scope="col">{t("租约时长", "Lease")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {workerLaneRows.map((row) => (
                  <TableRow key={row.key}>
                    <TableHead scope="row" className="font-medium text-foreground">
                      <div className="flex flex-wrap items-baseline gap-mx-xs">
                        <span>{row.processWorkerId}</span>
                        {row.pid != null && (
                          <span className="font-mono text-xs font-normal text-muted-foreground tabular-nums">
                            PID {row.pid}
                          </span>
                        )}
                      </div>
                    </TableHead>
                    <TableCell className="text-foreground">
                      {laneLabel(row.lane, t)}
                    </TableCell>
                    <TableCell className="tabular-nums">
                      <div className="flex flex-wrap items-center gap-mx-xs">
                        {laneHeartbeatTag(row.healthy, row.status, t)}
                        <span className="text-muted-foreground">
                          {row.heartbeatAgeSeconds != null
                            ? formatAge(row.heartbeatAgeSeconds, displayLocale)
                            : t("未上报", "Not reported")}
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="tabular-nums text-muted-foreground">
                      {row.leaseSeconds != null
                        ? t("{s} 秒", "{s}s").replace("{s}", String(row.leaseSeconds))
                        : t("未上报", "Not reported")}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <div className={compactRecordsClass}>
              {workerLaneRows.map((row) => (
                <dl key={row.key}>
                  <div>
                    <dt>{t("工作进程", "Worker")}</dt>
                    <dd className="font-medium text-foreground">
                      {workerLabel(row.processWorkerId, row.pid)}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("通道", "Lane")}</dt>
                    <dd>{laneLabel(row.lane, t)}</dd>
                  </div>
                  <div>
                    <dt>{t("距上次心跳", "Heartbeat age")}</dt>
                    <dd className="flex flex-wrap items-center justify-end gap-mx-xs">
                      {laneHeartbeatTag(row.healthy, row.status, t)}
                      <span>
                        {row.heartbeatAgeSeconds != null
                          ? formatAge(row.heartbeatAgeSeconds, displayLocale)
                          : t("未上报", "Not reported")}
                      </span>
                    </dd>
                  </div>
                  <div>
                    <dt>{t("租约时长", "Lease")}</dt>
                    <dd>
                      {row.leaseSeconds != null
                        ? t("{s} 秒", "{s}s").replace("{s}", String(row.leaseSeconds))
                        : t("未上报", "Not reported")}
                    </dd>
                  </div>
                </dl>
              ))}
            </div>
          </div>
        )}

        {showQueueLanes && (
          <div className={tableVariantsClass}>
            <Table
              label={t("队列通道积压", "Queue backlog by lane")}
              containerProps={{ className: wideTableClass }}
            >
              <TableHeader>
                <TableRow>
                  <TableHead scope="col">{t("通道", "Lane")}</TableHead>
                  <TableHead scope="col">{t("排队 / 执行", "Queued / Running")}</TableHead>
                  <TableHead scope="col">{t("最长排队等待", "Oldest queued")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {queueLaneRows.map((row) => (
                  <TableRow key={row.lane}>
                    <TableHead scope="row" className="font-medium text-foreground">
                      {laneLabel(row.lane, t)}
                    </TableHead>
                    <TableCell className="tabular-nums text-foreground">
                      {row.queued != null && row.running != null
                        ? `${row.queued} / ${row.running}`
                        : t("未上报", "Not reported")}
                    </TableCell>
                    <TableCell className="tabular-nums text-muted-foreground">
                      {!row.reported
                        ? t("未上报", "Not reported")
                        : row.oldestQueuedAgeSeconds != null
                          ? formatAge(row.oldestQueuedAgeSeconds, displayLocale)
                          : t("无排队", "None")}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <div className={compactRecordsClass}>
              {queueLaneRows.map((row) => (
                <dl key={row.lane}>
                  <div>
                    <dt>{t("通道", "Lane")}</dt>
                    <dd className="font-medium text-foreground">{laneLabel(row.lane, t)}</dd>
                  </div>
                  <div>
                    <dt>{t("排队 / 执行", "Queued / Running")}</dt>
                    <dd>
                      {row.queued != null && row.running != null
                        ? `${row.queued} / ${row.running}`
                        : t("未上报", "Not reported")}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("最长排队等待", "Oldest queued")}</dt>
                    <dd>
                      {!row.reported
                        ? t("未上报", "Not reported")
                        : row.oldestQueuedAgeSeconds != null
                          ? formatAge(row.oldestQueuedAgeSeconds, displayLocale)
                          : t("无排队", "None")}
                    </dd>
                  </div>
                </dl>
              ))}
            </div>
          </div>
        )}
      </div>
    </Panel>
  );
}
