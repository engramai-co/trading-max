"use client";

import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { CopyButton } from "@/components/ui/copy-button";
import {
  approvalUrl, connectionControls, isConfirmationId, maxConnectUrl, mcpUrl,
  type ConnectedAIAction, type ConnectedAIChange, type ConnectedAIStatus,
} from "@/lib/connected-ai";
import {
  changeConnectedAI, connectedAIKey, connectedAIQueryOptions,
  finishApprovalWindow, openApprovalWindow, pollingStatus,
} from "./connected-ai-query";
import { ApiError } from "./data";
import { Freshness, Notice, Panel, QueryError, Tag, TextLink, useCopy } from "./foundation";
import { WorkspaceAlertDialog } from "./overlay";
import { SettingsLoading } from "./settings-loading";
import { settingsRowClass, settingsRowCopyClass, settingsRowHeadingClass } from "./settings-styles";

const actionsClass = "flex min-w-0 flex-wrap items-center gap-mx-xs [&>button]:max-w-full [&>button]:whitespace-normal";

export function ConnectedAISettings({ localWorkspace }: { localWorkspace: boolean }) {
  const t = useCopy();
  const client = useQueryClient();
  const popup = useRef<Window | null>(null);
  const [pollStart, setPollStart] = useState(0);
  const [confirming, setConfirming] = useState(false);
  const [checkedId, setCheckedId] = useState<string | null>(null);
  const busy = useIsMutating({ mutationKey: connectedAIKey }) > 0;
  const query = useQuery({ ...connectedAIQueryOptions(pollStart), enabled: !busy });
  const change = useMutation({
    mutationKey: connectedAIKey,
    mutationFn: (body: ConnectedAIChange) => changeConnectedAI(client, body),
    networkMode: "always",
    gcTime: 0,
    onError: () => client.invalidateQueries({ queryKey: connectedAIKey }),
  });
  useEffect(() => () => {
    finishApprovalWindow(popup.current);
    popup.current = null;
  }, []);

  const controls = query.isSuccess ? connectionControls(query.data) : [];
  const confirmationId = !localWorkspace && controls.includes("connect") ? query.data?.confirmationId ?? null : null;
  if (checkedId !== null && checkedId !== confirmationId) setCheckedId(null);

  if (query.error instanceof ApiError && query.error.status === 403) {
    return <Panel title="Max Connect">
      <p className={settingsRowCopyClass}>{t(
        "只能在运行 Trading Max 的电脑上管理连接。请通过 localhost 或 127.0.0.1 打开设置。",
        "Manage connections only on the computer running Trading Max. Open Settings there via localhost or 127.0.0.1.",
      )}</p>
    </Panel>;
  }
  if (query.isPending) return <SettingsLoading section="connected-ai" />;
  if (query.isError) return <QueryError retry={query.refetch} error={query.error} showDataStatusLink={false} />;

  const status = query.data;
  const { state, error } = status;
  const confirmed = isConfirmationId(checkedId) && checkedId === confirmationId;
  const canConnect = confirmationId === null || (confirmed && !query.isFetching);
  const deviceUrl = approvalUrl(status);
  const linked = state === "connected" || state === "paused" || state === "connecting" || state === "reconnecting";
  const notReady = state === "unavailable" || error === "not_ready";
  const stateLabel = {
    unavailable: t("暂不可用", "Unavailable"),
    disconnected: t("未连接", "Not connected"),
    connecting: t("正在连接", "Connecting"),
    awaiting_approval: t("等待授权", "Awaiting approval"),
    connected: t("在线", "Online"),
    reconnecting: t("正在重新连接", "Reconnecting"),
    paused: t("已暂停", "Paused"),
    revoked: t("授权已撤销", "Access revoked"),
    replaced: t("连接已被替换", "Connection replaced"),
    outdated: t("需要更新", "Update required"),
    error: t("连接异常", "Connection error"),
  }[state];
  const labels = {
    connect: state === "error" ? t("重试", "Try again") : t("连接", "Connect"),
    cancel: t("取消", "Cancel"),
    pause: t("暂停", "Pause"),
    resume: t("恢复", "Resume"),
    disconnect: t("断开连接", "Disconnect"),
  };
  const errors: Record<string, string> = {
    denied: t("授权请求已被拒绝。", "The connection request was denied."),
    expired: t("授权码已过期，请重新获取。", "The code expired. Try again for a new code."),
    gateway_unavailable: t("暂时无法访问 Max Connect。", "Could not reach Max Connect."),
    credential_store_unavailable: t("请解锁系统凭据存储后重试。", "Unlock the system credential store and try again."),
    revocation_pending: t("撤销授权尚未完成，请再次断开连接。", "Revocation is pending. Try disconnecting again."),
  };

  function submit(action: ConnectedAIAction) {
    if (client.isMutating({ mutationKey: connectedAIKey }) || !controls.includes(action)) return;
    const current = client.getQueryState(connectedAIKey);
    if (action === "connect" && (!canConnect || current?.data !== status)) return;
    setPollStart(current ? current.dataUpdateCount + current.errorUpdateCount : 0);
    if (action === "connect") {
      setCheckedId(null);
      popup.current = openApprovalWindow(t("正在打开 Max Connect…", "Opening Max Connect…"));
    }
    change.mutate(action === "connect" && confirmed ? { action, confirmationId: checkedId } : { action }, {
      onSettled: (next) => {
        finishApprovalWindow(popup.current, next);
        popup.current = null;
        setConfirming(false);
      },
    });
  }

  return <>
    <Panel title="Max Connect" description={t(
      "智能体可读取证券代码、占比、收益率和部分交易与事件日期。金额、持仓数量和账户编号不共享，智能体无法下单。",
      "Agents can read tickers, weights, returns and selected trade and event dates. Amounts, share quantities and account IDs stay private. Agents cannot trade.",
    )}>
      <div className={settingsRowClass + " flex-wrap"}>
        <div className="min-w-0">
          <div className={actionsClass} role="status">
            <Tag tone={state === "connected" ? "good" : state === "error" ? "warn" : "neutral"}>{stateLabel}</Tag>
            {linked && status.since && <Freshness date={status.since} label={t("自", "Since")} />}
            {confirmationId !== null && <TextLink inline href="/">{t("查看组合总览", "View Overview")}</TextLink>}
          </div>
          {notReady && localWorkspace && <p className={settingsRowCopyClass}>
            {t("请先同步真实账户并核对余额。", "Sync a live account and confirm its balances first.")}{" "}
            <TextLink inline href="/settings?tab=accounts">{t("账户与数据", "Accounts & data")}</TextLink>
          </p>}
          {notReady && !localWorkspace && <p className={settingsRowCopyClass}>
            {t(
              "请在「数据状态」中选择「账户与流水」，点击「开始更新」。更新后，核对「组合总览」中的总额是否与 Trading 212 一致。",
              "In Data status, select Accounts & history, then Start update. When it finishes, compare the totals in Overview with Trading 212.",
            )}{" "}
            <TextLink inline href="/health">{t("前往数据状态", "Go to Data status")}</TextLink>
          </p>}
          {deviceUrl && <div className={actionsClass + " mt-2"}>
            <code className="select-all wrap-anywhere font-mono text-xl font-semibold tracking-wider">{status.userCode}</code>
            <TextLink external href={deviceUrl}>{t("打开授权页面", "Open approval page")}</TextLink>
          </div>}
          {state === "error" && !notReady && <p className={settingsRowCopyClass}>
            {errors[error ?? ""] ?? t("未能完成连接，请重试。", "Could not complete the connection. Try again.")}
          </p>}
          {state === "outdated" && <p className={settingsRowCopyClass}>
            {t("请更新 Trading Max 后重新连接。", "Update Trading Max to reconnect.")}
          </p>}
          {confirmationId !== null && <Checkbox className="mt-2" checked={confirmed} disabled={busy || query.isFetching}
            onCheckedChange={(checked) => setCheckedId(checked ? confirmationId : null)}
            label={t("我已核对「组合总览」中的账户余额，确认与 Trading 212 一致。", "I checked that the balances in Overview match Trading 212.")} />}
        </div>
        {controls.length > 0 && <div className={actionsClass}>
          {pollingStatus(status) && <Button type="button" variant="ghost" disabled={busy || query.isFetching} onClick={() => void query.refetch()}>
            {t("检查状态", "Check status")}
          </Button>}
          {controls.map((action) => <Button key={action} type="button"
            variant={action === "connect" || action === "resume" ? "default" : action === "disconnect" ? "ghost" : "secondary"}
            disabled={busy || (action === "connect" && !canConnect)}
            loading={change.isPending && change.variables.action === action && action !== "disconnect"}
            onClick={() => action === "disconnect" ? setConfirming(true) : submit(action)}>
            {labels[action]}
          </Button>)}
        </div>}
      </div>
      {change.isError && <Notice tone="bad">{t("未能更新连接，请重试。", "Could not update the connection. Try again.")}</Notice>}
    </Panel>
    {linked && !notReady && <ConnectedAgents status={status} />}
    <WorkspaceAlertDialog open={confirming && controls.includes("disconnect")} onClose={() => setConfirming(false)}
      preventDismiss={busy} title={t("断开 Max Connect？", "Disconnect Max Connect?")}>
      <p>{t("所有已授权的智能体都将无法再访问此工作区。", "All authorised agents will lose access to this workspace.")}</p>
      <div className={actionsClass + " mt-6 justify-end"}>
        <Button type="button" data-autofocus variant="secondary" disabled={busy} onClick={() => setConfirming(false)}>
          {t("保留连接", "Keep connection")}
        </Button>
        <Button type="button" variant="destructive" loading={busy} onClick={() => submit("disconnect")}>{labels.disconnect}</Button>
      </div>
    </WorkspaceAlertDialog>
  </>;
}

function ConnectedAgents({ status }: { status: ConnectedAIStatus }) {
  const t = useCopy();
  const { agents } = status;
  const feedback = { copiedLabel: t("已复制", "Copied"), failedLabel: t("复制失败", "Copy failed") };
  const instruction = t(
    "请通过 MCP（Streamable HTTP + OAuth）连接 Trading Max（{url}），仅申请 portfolio.read 权限。直接持仓中占比最高的三项各占已投资资产的多少？请注明数据截至时间并附上来源链接。",
    "Connect to Trading Max via MCP (Streamable HTTP + OAuth) at {url} with portfolio.read only. What are my three largest direct holdings by weight in invested assets? Include the as-of date and links to the figures.",
  ).replace("{url}", mcpUrl);
  return <Panel title={t("已授权的智能体", "Authorised agents")}
    action={<TextLink external href={maxConnectUrl}>{t("管理", "Manage")}</TextLink>}>
    {agents?.length ? <ul>
      {agents.map((agent, index) => <li key={index} className={settingsRowClass + " flex-wrap"}>
        <bdi className={settingsRowHeadingClass + " min-w-0 wrap-anywhere"}>{agent.name}</bdi>
        <span className="text-sm text-muted-foreground">
          {agent.disclosure === "ratios" ? t("仅比例", "Ratios only") : t("已授权金额，此 Hub 仅提供比例", "Amounts authorised, ratios only from this Hub")}
        </span>
      </li>)}
    </ul> : <p className={settingsRowCopyClass}>
      {agents ? t("尚未授权任何智能体。", "No agents authorised yet.") : t("暂时无法获取智能体列表。", "Agent list unavailable.")}
    </p>}
    <div className={actionsClass + " mt-5"}>
      <CopyButton label={t("复制 MCP 地址", "Copy MCP URL")} value={mcpUrl} {...feedback} />
      <CopyButton label={t("复制 Muse 连接指令", "Copy Muse instruction")} value={instruction} {...feedback} />
    </div>
  </Panel>;
}
