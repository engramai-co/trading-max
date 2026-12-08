import type { AssistantSettings } from "@/lib/types";

export const ASSISTANT_NAME = "MaxAI";
export const conversationsErasedEvent = "assistant-conversations-erased";
export const assistantSettingsChange = "trading_max-assistant-settings-revision";
export const assistantStatusKey = ["assistant-status"] as const;
export const assistantSettingsKey = ["workspace-assistant-settings"] as const;
export const DISCLOSURE_REVISION = 2;

export type AssistantSettingsNotification = {
  revision: number;
  visible?: boolean;
  settings?: AssistantSettings;
};

function isAssistantSettings(value: unknown): value is AssistantSettings {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const record = value as Record<string, unknown>;
  return typeof record.enabled === "boolean"
    && typeof record.visible === "boolean"
    && typeof record.revision === "number"
    && typeof record.consentRevision === "number"
    && typeof record.backgroundBriefsEnabled === "boolean"
    && typeof record.shareValuationAssumptions === "boolean"
    && Array.isArray(record.providers)
    && Array.isArray(record.integrations);
}

export function serializeAssistantSettingsChange(
  settings: AssistantSettings | Pick<AssistantSettings, "revision" | "visible">,
) {
  if (isAssistantSettings(settings)) return JSON.stringify(settings);
  return JSON.stringify({ revision: settings.revision, visible: settings.visible });
}

export function parseAssistantSettingsChange(value: string | null): AssistantSettingsNotification | null {
  if (!value) return null;
  try {
    const parsed: unknown = JSON.parse(value);
    if (typeof parsed === "number") return { revision: parsed };
    if (isAssistantSettings(parsed)) {
      return { revision: parsed.revision, visible: parsed.visible, settings: parsed };
    }
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const record = parsed as { revision?: unknown; visible?: unknown };
      if (typeof record.revision === "number" || typeof record.visible === "boolean") {
        return {
          revision: typeof record.revision === "number" ? record.revision : 0,
          visible: typeof record.visible === "boolean" ? record.visible : undefined,
        };
      }
    }
  } catch {}
  return null;
}

export function connectedAssistantModels(settings: AssistantSettings) {
  return settings.providers.flatMap((provider) => {
    const connection = settings.integrations.find((item) => item.provider === provider.provider);
    if (!connection?.configured || !connection.enabled || connection.needsSecret) return [];
    if (provider.freeformModels && connection.lastTestStatus !== "succeeded") return [];

    const models = new Set(provider.freeformModels ? connection.assistantModels : provider.models);
    if (connection.model) models.add(connection.model);
    const prefix = provider.provider + "/";
    if (!provider.freeformModels && settings.route?.startsWith(prefix)) models.add(settings.route.slice(prefix.length));
    return [...models].map((model) => ({
      value: prefix + model,
      label: provider.label + " · " + model,
      provider: provider.provider,
      recipient: provider.label,
      destination: provider.local ? (connection.baseUrl ?? provider.baseUrl) : provider.baseUrl,
      local: provider.local,
      model,
    }));
  });
}

type ModelOption = ReturnType<typeof connectedAssistantModels>[number];

export function complexAssistantModels(settings: AssistantSettings, models: ModelOption[], quick?: ModelOption) {
  const connection = quick ?? consentedFreeformConnection(settings, models);
  const provider = settings.providers.find((item) => item.provider === connection?.provider);
  if (!provider || !connection) return { options: [], defaultModel: undefined };
  const eligible = provider.complexModels ?? [];
  const options = models.filter((model) => model.provider === connection.provider && model.destination === connection.destination &&
    (provider.freeformModels || eligible.includes(model.model)));
  const defaultModel = !quick || provider.freeformModels || eligible.length === 0 || eligible.includes(quick.model)
    ? quick
    : options.find((model) => model.model === eligible[0]);
  return { options, defaultModel };
}

export function consentedFreeformConnection(settings: AssistantSettings, models: ModelOption[]) {
  if (!settings.route || settings.acceptedConsentRevision !== settings.consentRevision) return undefined;
  const provider = settings.providers.find((item) => settings.route?.startsWith(item.provider + "/"));
  if (!provider?.freeformModels) return undefined;
  return models.find((model) => model.provider === provider.provider && model.destination === settings.acceptedDestination);
}
