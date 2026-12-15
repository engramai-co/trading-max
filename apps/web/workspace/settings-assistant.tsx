"use client";

import { spendError } from "./assistant/status-label";

import { WorkspaceAlertDialog, WorkspaceDialog } from "./overlay";
import { Switch } from "@/components/ui/switch";
import { hashKey, type QueryClient, useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { FieldLabel } from "@/components/ui/field";
import { identifierHints, Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { clearOverviewBriefLayout } from "@/lib/overview-layout-storage";
import { cn } from "@/lib/utils";
import type { AssistantModelRegistration, AssistantSettings, AssistantUpdate, UserProfile } from "@/lib/types";
import { useBuildNavigationGuard } from "@/ui/publication-provider";
import { useSnapshotCacheScope } from "@/ui/snapshot-cache-provider";
import { api, ApiError, jsonRequest } from "./data";
import { Notice, Panel, QueryError, QueryReadStatus, useCopy } from "./foundation";
import { workspaceProfileKey } from "./profile";
import {
  ASSISTANT_NAME,
  assistantSettingsChange,
  assistantSettingsKey,
  complexAssistantModels,
  connectedAssistantModels,
  consentedFreeformConnection,
  conversationsErasedEvent,
  DISCLOSURE_REVISION,
  serializeAssistantSettingsChange,
} from "./assistant-settings";
import { NativePicker } from "./picker";
import { SettingsLoading } from "./settings-loading";
import {
  guardSettingsFormEnter,
  settingsRetryLinkClass,
  settingsRowClass,
  settingsRowHeadingClass,
  settingsSwitchOffsetClass,
  settingsSwitchRowClass,
} from "./settings-styles";

const path = "/settings/assistant";
const actionKey = [...assistantSettingsKey, "action"];
const workspaceProfileHash = hashKey(workspaceProfileKey);
type ProfileSyncState = {
  partial: boolean;
  desired: Pick<UserProfile, "assistantEnabled" | "assistantVisible"> | null;
};
const profileSyncStates = new WeakMap<QueryClient, ProfileSyncState>();
const subscribedClients = new WeakSet<QueryClient>();

function getProfileSyncState(client: QueryClient): ProfileSyncState {
  let state = profileSyncStates.get(client);
  if (!state) {
    state = { partial: false, desired: null };
    profileSyncStates.set(client, state);
  }
  if (!subscribedClients.has(client)) {
    subscribedClients.add(client);
    client.getQueryCache().subscribe((event) => {
      if (hashKey(event.query.queryKey) !== workspaceProfileHash) return;
      const current = profileSyncStates.get(client);
      if (!current) return;
      if (event.type === "removed") {
        current.partial = false;
        current.desired = null;
        return;
      }
      if (event.type === "updated" && event.action.type === "success" && !event.action.manual) {
        current.partial = false;
        const desired = current.desired;
        current.desired = null;
        const arrived = event.query.state.data as UserProfile | undefined;
        if (desired && arrived && (arrived.assistantEnabled !== desired.assistantEnabled || arrived.assistantVisible !== desired.assistantVisible)) {
          client.setQueryData<UserProfile>(workspaceProfileKey, (previous) =>
            previous ? { ...previous, ...desired } : previous,
          );
          void client.invalidateQueries({ queryKey: workspaceProfileKey, exact: true });
        }
      }
    });
  }
  return state;
}

export async function publishAssistantSettings(client: QueryClient, next: AssistantSettings, scope?: string) {
  if (!next.visible) clearOverviewBriefLayout(scope);
  await client.cancelQueries({ queryKey: assistantSettingsKey, exact: true });
  client.setQueryData(assistantSettingsKey, next);
  const assistantEnabled = next.enabled && next.acceptedConsentRevision === next.consentRevision;
  const syncState = getProfileSyncState(client);
  let hadProfile = false;
  client.setQueryData<UserProfile>(workspaceProfileKey, (previous) => {
    hadProfile = previous !== undefined;
    if (!previous) {
      syncState.partial = true;
      return {
        profileId: "local",
        displayName: "",
        initials: "",
        avatarColor: "",
        locale: "zh",
        baseCurrency: "GBP",
        timezone: "Europe/London",
        accountLabels: {},
        revision: 0,
        updatedAt: next.updatedAt,
        assistantEnabled,
        assistantVisible: next.visible,
      };
    }
    return { ...previous, assistantEnabled, assistantVisible: next.visible };
  });
  const fetchingProfile = client.isFetching({ queryKey: workspaceProfileKey, exact: true }) > 0;
  if (!hadProfile || (syncState.partial && !fetchingProfile)) {
    syncState.desired = null;
    void client.invalidateQueries({ queryKey: workspaceProfileKey, exact: true });
  } else if (fetchingProfile) {
    syncState.desired = { assistantEnabled, assistantVisible: next.visible };
  } else {
    syncState.desired = null;
  }
  try { localStorage.setItem(assistantSettingsChange, serializeAssistantSettingsChange(next)); } catch {}
}

type ModelOption = ReturnType<typeof connectedAssistantModels>[number];
type Dialog = { kind: "consent"; option: ModelOption; complexModel?: string; enable: boolean; revision: number }
  | { kind: "register"; option: ModelOption; revision: number }
  | { kind: "delete" };

function registrationConflict(error: unknown) {
  return error instanceof ApiError && (error.status === 403 || error.status === 409);
}

export function AssistantPreferences({ openModels }: { openModels: () => void }) {
  const t = useCopy();
  const query = useQuery({
    queryKey: assistantSettingsKey,
    queryFn: ({ signal }) => api<AssistantSettings>(path, { signal }),
    staleTime: 0,
    retry: 1,
  });
  return <>
    <QueryReadStatus
      label={t("助手设置", "Assistant settings")}
      failed={query.isError && !query.data}
      ready={Boolean(query.data) && !query.isError}
      error={query.error}
    />
    {!query.data ? (
      query.isPending ? <SettingsLoading section="assistant" /> : <QueryError retry={query.refetch} error={query.error} />
    ) : <>
      {query.isError && <Notice tone="bad">{t("设置未能重新载入。", "Settings could not be reloaded.")}{" "}
        <button type="button" className={settingsRetryLinkClass} onClick={() => void query.refetch()}>{t("重试", "Retry")}</button>
      </Notice>}
      <AssistantControls settings={query.data} openModels={openModels} />
    </>}
  </>;
}

function AssistantControls({ settings, openModels }: { settings: AssistantSettings; openModels: () => void }) {
  const t = useCopy();
  const client = useQueryClient();
  const overviewScope = useSnapshotCacheScope();
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const modelId = useId();
  useBuildNavigationGuard(Boolean(dialog));
  const models = connectedAssistantModels(settings);
  const selected = settings.route ? models.find((option) => option.value === settings.route) : models[0];
  const { options: complexOptions, defaultModel: complexDefault } = complexAssistantModels(settings, models, selected);
  const complex = settings.complexRoute ? complexOptions.find((option) => option.value === settings.complexRoute) : complexDefault;
  const consented = settings.acceptedConsentRevision === settings.consentRevision;
  const consentedModel = (option?: ModelOption) => Boolean(consented && option &&
    settings.route?.startsWith(option.provider + "/") && settings.acceptedDestination === option.destination);
  const selectedConsent = settings.route === selected?.value && consentedModel(selected);
  const complexConsent = consentedModel(complex);
  const enabled = settings.enabled && consented;
  const testedModels = [selectedConsent ? selected : undefined, complexConsent ? complex : undefined]
    .filter((option, index, all): option is ModelOption => Boolean(option && all.indexOf(option) === index));
  const currentDisclosure = settings.consentRevision === DISCLOSURE_REVISION;
  const freeform = currentDisclosure ? consentedFreeformConnection(settings, models) : undefined;
  const busy = useIsMutating({ mutationKey: actionKey }) > 0;
  const inFlight = () => client.isMutating({ mutationKey: actionKey }) > 0;

  async function publishSettings(next: AssistantSettings) {
    await publishAssistantSettings(client, next, overviewScope);
    setDialog(null);
  }

  function refreshAfterConflict() {
    setDialog(null);
    return client.invalidateQueries({ queryKey: assistantSettingsKey, exact: true });
  }

  const save = useMutation({
    mutationKey: actionKey,
    mutationFn: (change: AssistantUpdate) => api<AssistantSettings>(path, jsonRequest("PUT", change)),
    onSuccess: publishSettings,
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) return refreshAfterConflict();
    },
  });
  const probe = useMutation({
    mutationKey: actionKey,
    mutationFn: async (tested: ModelOption[]) => {
      const results = await Promise.allSettled(tested.map((option) =>
        api("/settings/llm/providers/" + option.provider + "/assistant/test", jsonRequest("POST", { model: option.model }))));
      const failures = results.flatMap((result, index) => result.status === "rejected" ?
        [{ model: tested[index].model, error: result.reason as unknown }] : []);
      return failures;
    },
  });
  const register = useMutation({
    mutationKey: actionKey,
    mutationFn: ({ option, candidate }: { option: ModelOption; candidate: AssistantModelRegistration }) =>
      api<AssistantSettings>("/settings/llm/providers/" + option.provider + "/assistant/models", jsonRequest("POST", candidate)),
    onSuccess: publishSettings,
    onError: (error) => {
      if (registrationConflict(error)) return refreshAfterConflict();
    },
  });
  const erase = useMutation({
    mutationKey: actionKey,
    mutationFn: () => api<void>("/assistant/conversations", { method: "DELETE" }),
    onSuccess: () => {
      client.setQueryData(["assistant-conversations"], []);
      window.dispatchEvent(new Event(conversationsErasedEvent));
      setDialog(null);
    },
  });
  function reset() {
    save.reset();
    probe.reset();
    register.reset();
    erase.reset();
  }
  function update(change: AssistantUpdate) {
    if (inFlight()) return;
    reset();
    save.mutate({ expectedRevision: settings.revision, ...change });
  }
  function consent(option: ModelOption, enable: boolean) {
    reset();
    const complexModel = option.value === selected?.value ? complex :
      complexAssistantModels(settings, models, option).defaultModel;
    setDialog({ kind: "consent", option, complexModel: complexModel?.model, enable, revision: settings.revision });
  }
  const settingsChanged = t("设置已更改。请检查最新设置后重试。", "Settings changed. Check the latest settings and try again.");
  const saveError = save.isError && <Notice tone="bad">{save.error instanceof ApiError && save.error.status === 409
    ? settingsChanged
    : t("未能保存。请检查模型连接后重试。", "Could not save. Check the model connection and try again.")}</Notice>;
  const preferences = [
    { key: "backgroundBriefsEnabled", label: t("后台预写简报", "Write briefs in the background") },
    { key: "shareValuationAssumptions", label: t("分享已保存的估值假设", "Share saved valuation assumptions") },
  ] as const;
  const canProbe = enabled && testedModels.length > 0;
  const probeMatches = canProbe && probe.variables?.length === testedModels.length &&
    probe.variables.every((option, index) => option.value === testedModels[index].value &&
      option.destination === testedModels[index].destination);
  const probeFailures = probeMatches ? probe.data : undefined;

  const closeDialog = () => { if (!inFlight()) setDialog(null); };
  return <Panel
    className="mx-assistant-settings [&>.mx-panel-heading]:flex-row [&>.mx-panel-heading]:items-center"
    title={ASSISTANT_NAME}
    action={<Switch
      className={cn("mx-assistant-enable", settingsSwitchOffsetClass)}
      aria-label={t("启用 ", "Enable ") + ASSISTANT_NAME}
      saving={save.isPending && save.variables.enabled != null}
      checked={enabled} disabled={busy || (!enabled && (!currentDisclosure || (!selected && !complexConsent)))}
      onCheckedChange={() => {
        if (inFlight()) return;
        if (enabled) update({ enabled: false });
        else if (selectedConsent || complexConsent) update({ enabled: true });
        else if (selected) consent(selected, true);
      }}
    />}
  >
    <div className={settingsRowClass}>
      <Switch className={settingsSwitchRowClass} label={t("在界面上显示 {name}", "Show {name} in the interface").replace("{name}", ASSISTANT_NAME)}
        labelPosition="left" saving={save.isPending && save.variables.visible != null}
        checked={settings.visible} disabled={busy}
        onCheckedChange={(checked) => update({ visible: checked })} />
    </div>
    <div className={cn(settingsRowClass, "flex-wrap items-end justify-start gap-3")}>
      {models.length ? <>
        <div role="group" aria-label={t("模型", "Models")} className="flex min-w-0 flex-1 basis-96 flex-wrap items-end gap-3">
          <NativePicker label={t("简单任务", "Quick tasks")} className="flex-1 basis-48"
            value={selected?.value ?? ""} disabled={busy}
            options={[...(!selected ? [{ value: "", label: t("请选择已连接的模型", "Choose a connected model"), disabled: true }] : []), ...models.map(({ value, label }) => ({ value, label }))]}
            onChange={(event) => {
              const option = models.find((item) => item.value === event.currentTarget.value);
              if (!option || inFlight()) return;
              if (consented && (settings.route?.split("/")[0] !== option.provider || settings.acceptedDestination !== option.destination)) {
                consent(option, enabled);
              } else update({ route: option.value });
            }} />
          <NativePicker label={t("复杂任务", "Complex tasks")} className="flex-1 basis-48"
            value={complex ? settings.complexRoute ?? "" : "unavailable"} disabled={busy || !complexOptions.length && !complexDefault}
            options={[
              ...(!complex ? [{ value: "unavailable", label: t("模型不可用", "Model unavailable"), disabled: true }] : []),
              ...(complexDefault ? [{ value: "", label: t("默认 · ", "Default · ") + complexDefault.model }] : []),
              ...complexOptions.map(({ value, model }) => ({ value, label: model })),
            ]}
            onChange={(event) => update({ route: settings.route ? undefined : selected?.value, complexRoute: event.currentTarget.value || null })} />
        </div>
        <Button type="button" variant="secondary" disabled={!canProbe || busy} loading={probe.isPending} loadingLabel={t("测试中…", "Testing…")} onClick={() => {
          if (!canProbe || inFlight()) return;
          reset();
          probe.mutate(testedModels);
        }}>{t("测试工具调用", "Test tool calls")}</Button>
        {freeform && <Button type="button" variant="secondary" disabled={busy} onClick={() => {
          if (inFlight()) return;
          reset();
          setDialog({kind: "register", option: freeform, revision: settings.revision});
        }}>{t("添加模型", "Add model")}</Button>}
      </> : <>
        <h3 className={settingsRowHeadingClass}>{t("尚无已连接的模型", "No connected model")}</h3>
        <Button type="button" variant="secondary" onClick={openModels}>{t("连接模型", "Connect a model")}</Button>
      </>}
    </div>
    {models.length > 0 && settings.route && !selected && <Notice tone="warn">{t("已选模型不可用。请重新连接或选择其他模型。", "The selected model is unavailable. Reconnect it or choose another model.")}</Notice>}
    {settings.complexRoute && !complex && <Notice tone="warn">{t("已选复杂任务模型不可用。", "The complex model is unavailable.")}</Notice>}
    {!currentDisclosure && <Notice tone="warn">{t("请更新工作区以查看当前同意条款。", "Update the workspace to review the current consent terms.")}</Notice>}
    {probeFailures?.length === 0 && <Notice tone="good">{t("工具调用测试通过。", "Tool call succeeded.")}</Notice>}
    {probeFailures?.map(({ model, error }) => <Notice key={model} tone="bad">
      <strong>{model}</strong>{" "}{error instanceof ApiError && error.code === "assistant_tools_unsupported"
        ? t("未能调用工具。请选择其他模型。", "could not call a tool. Choose another model.")
        : spendError(error instanceof ApiError ? error.code : undefined, t) ?? t("工具测试失败。请检查模型连接后重试。", "failed the tool test. Check the model connection and try again.")}
    </Notice>)}
    {preferences.map(({ key, label }) => <div key={key} className={settingsRowClass}>
      <Switch className={settingsSwitchRowClass} label={label} labelPosition="left"
        saving={save.isPending && save.variables[key] != null}
        checked={settings[key]} disabled={busy || !currentDisclosure}
        onCheckedChange={(checked) => update({ [key]: checked })} />
    </div>)}
    <div className="mt-mx-md flex flex-wrap items-center gap-mx-md">
      <Button type="button" variant="secondary" disabled={busy || settings.acceptedConsentRevision === null}
        onClick={() => update({ enabled: false, acceptedConsentRevision: null })}>{t("撤回同意", "Withdraw consent")}</Button>
      <Button type="button" variant="secondary" disabled={busy} onClick={() => { reset(); setDialog({ kind: "delete" }); }}>{t("删除对话", "Delete conversations")}</Button>
    </div>
    {!dialog && saveError}
    {!dialog && registrationConflict(register.error) && <Notice tone="bad">{settingsChanged}</Notice>}
    {erase.isSuccess && <Notice tone="good">{t("已删除此工作区中的对话。", "Conversations deleted from this workspace.")}</Notice>}
    <span role="status" className="sr-only">{save.isPending ? t("正在保存…", "Saving…") : save.isSuccess ? t("已保存", "Saved") : null}</span>
    <WorkspaceDialog open={dialog?.kind === "register"} onClose={closeDialog} preventDismiss={busy}
      className="mx-assistant-dialog" title={t("添加模型", "Add model")}>
      {dialog?.kind === "register" && <form className="flex flex-col gap-mx-md" method="post"
        onKeyDown={guardSettingsFormEnter} onSubmit={(event) => {
          event.preventDefault();
          const model = String(new FormData(event.currentTarget).get("model") ?? "").trim();
          if (inFlight() || !model) return;
          register.mutate({ option: dialog.option, candidate: { model, expectedRevision: dialog.revision } });
        }}>
        <div className="flex flex-col gap-2">
          <FieldLabel htmlFor={modelId}>{t("模型 ID", "Model ID")}</FieldLabel>
          <Input id={modelId} name="model" type="text" required maxLength={128} autoComplete="off"
            {...identifierHints} data-autofocus readOnly={busy} />
        </div>
        {register.isError && <Notice tone="bad">{register.error instanceof ApiError &&
          register.error.code === "assistant_tools_unsupported"
          ? t("此模型未能调用工具。", "This model could not call a tool.")
          : spendError(register.error instanceof ApiError ? register.error.code : undefined, t) ?? t("未能添加模型。请检查模型 ID 和连接后重试。", "Could not add the model. Check the model ID and connection.")}
        </Notice>}
        <div className="flex flex-wrap items-center justify-end gap-mx-md">
          <Button type="button" variant="secondary" disabled={busy} onClick={closeDialog}>{t("取消", "Cancel")}</Button>
          <Button type="submit" disabled={busy} loading={register.isPending}
            loadingLabel={t("测试中…", "Testing…")}>{t("测试并保存", "Test and save")}</Button>
        </div>
      </form>}
    </WorkspaceDialog>
    <WorkspaceDialog open={dialog?.kind === "consent"} onClose={closeDialog} preventDismiss={busy}
      className="mx-assistant-dialog" title={t("同意向模型分享数据", "Consent to share data")}>
      {dialog?.kind === "consent" && <div className="flex flex-col gap-mx-md">
        <p className="wrap-anywhere"><strong>{dialog.option.recipient} ({[...new Set([dialog.option.model, dialog.complexModel].filter(Boolean))].join(", ")}){dialog.option.local && <> · {dialog.option.destination}</>}</strong>{" "}{t(
          "将收到你的消息、当前对话和工具读取的数据，包括持仓和金额。",
          "will receive your question, this conversation and the data read by tools, including holdings and amounts.",
        )}</p>
        <p>{t(
          "默认开启后台预写。数据更新后会提前生成日报、周报、财报速读和复盘习惯，每日运行次数有上限。",
          "Background writing is on by default. After data updates, it prepares daily, weekly and earnings briefs and review habits, with a daily run cap.",
        )}</p>
        <p>{t(
          "起草或讨论估值时，默认会将你保存的增长率、折现率等假设发给该提供商。你可以分别关闭假设分享和后台预写。",
          "When you draft or discuss a valuation, your saved assumptions, such as growth and discount rates, go to this provider by default. You can turn off assumption sharing and background writing separately.",
        )}</p>
        {saveError}
        <div className="flex flex-wrap items-center justify-end gap-mx-md">
          <Button type="button" data-autofocus variant="secondary" disabled={busy} onClick={() => setDialog(null)}>{t("取消", "Cancel")}</Button>
          <Button type="button" disabled={busy || !currentDisclosure} loading={save.isPending} loadingLabel={t("保存中…", "Saving…")} onClick={() => update({
            route: dialog.option.value, enabled: dialog.enable, expectedRevision: dialog.revision,
            acceptedConsentRevision: DISCLOSURE_REVISION, expectedConsentDestination: dialog.option.destination,
          })}>{dialog.enable ? t("同意并启用", "Agree and enable") : t("同意并保存", "Agree and save")}</Button>
        </div>
      </div>}
    </WorkspaceDialog>
    <WorkspaceAlertDialog open={dialog?.kind === "delete"} onClose={closeDialog} preventDismiss={busy}
      className="mx-assistant-dialog" title={t("删除所有对话？", "Delete all conversations?")}>
      {dialog?.kind === "delete" && <div className="flex flex-col gap-mx-md">
        <p>{t("此工作区保存的所有对话和消息将永久删除。", "All conversations and messages saved in this workspace will be permanently deleted.")}</p>
        {erase.isError && <Notice tone="bad">{erase.error instanceof ApiError && erase.error.code === "assistant_busy"
          ? t("请在当前回复结束后重试。", "Wait for the current reply to finish, then try again.")
          : t("未能删除对话，请重试。", "Could not delete conversations. Try again.")}</Notice>}
        <div className="flex flex-wrap items-center justify-end gap-mx-md">
          <Button type="button" data-autofocus variant="secondary" disabled={busy} onClick={() => setDialog(null)}>{t("取消", "Cancel")}</Button>
          <Button type="button" variant="destructive" disabled={busy} loading={erase.isPending} loadingLabel={t("删除中…", "Deleting…")}
            onClick={() => { if (!inFlight()) erase.mutate(); }}>{t("删除所有对话", "Delete all conversations")}</Button>
        </div>
      </div>}
    </WorkspaceAlertDialog>
  </Panel>;
}
