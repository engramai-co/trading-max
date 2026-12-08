import { describe, expect, it } from "vitest";
import type { AssistantSettings } from "@/lib/types";
import {
  complexAssistantModels,
  connectedAssistantModels,
  consentedFreeformConnection,
  parseAssistantSettingsChange,
  serializeAssistantSettingsChange,
} from "./assistant-settings";

const settings: AssistantSettings = {
  enabled: false, visible: true, acceptedDestination: null, acceptedConsentRevision: null, acceptedAt: null, consentRevision: 2, revision: 1, updatedAt: "",
  route: "openai/legacy", reasoning: null, shareValuationAssumptions: true, backgroundBriefsEnabled: true,
  providers: [
    { provider: "openai", label: "OpenAI", models: ["current", "standard", "pro", "max"], defaultModel: "current", complexModels: ["pro", "max"], freeformModels: false, local: false, authMethod: "api_key", baseUrl: "" },
    { provider: "ollama", label: "Ollama", models: [], defaultModel: null, freeformModels: true, local: true, authMethod: "optional_api_key", baseUrl: "" },
  ],
  integrations: [
    { provider: "openai", integrationId: "openai:default", revision: 1, lastTestStatus: "succeeded", configured: true, enabled: true, model: "current", needsSecret: false, updatedAt: "" },
    { provider: "ollama", integrationId: "ollama:default", revision: 1, configured: true, enabled: true, model: "local/model", assistantModels: ["local/model", "local/second"], needsSecret: false, lastTestStatus: "succeeded", updatedAt: "" },
  ],
};

describe("connected assistant models", () => {
  it("keeps a saved legacy model and preserves free-form model IDs with slashes", () => {
    expect(connectedAssistantModels(settings).map((option) => option.value)).toEqual(["openai/current", "openai/standard", "openai/pro", "openai/max", "openai/legacy", "ollama/local/model", "ollama/local/second"]);
  });
  it("omits disconnected, disabled, missing-key and untested free-form connections", () => {
    for (const override of [{ enabled: false }, { configured: false }, { needsSecret: true }]) {
      expect(connectedAssistantModels({ ...settings, integrations: settings.integrations.map((item) => ({ ...item, ...override })) })).toEqual([]);
    }
    expect(connectedAssistantModels({ ...settings, integrations: [{ ...settings.integrations[1], lastTestStatus: "failed" }] })).toEqual([]);
  });
});


describe("complex assistant models", () => {
  const models = connectedAssistantModels(settings);
  it.each([
    ["openai/current", "openai/pro"],
    ["openai/standard", "openai/pro"],
    ["openai/legacy", "openai/pro"],
    ["openai/max", "openai/max"],
  ])("filters to the tier floor and resolves the default for %s", (quick, effective) => {
    const { options, defaultModel } = complexAssistantModels(settings, models, models.find((model) => model.value === quick));
    expect(options.map((option) => option.value)).toEqual(["openai/pro", "openai/max"]);
    expect(defaultModel?.value).toBe(effective);
  });

  it("offers all tested freeform models and defaults to the quick model", () => {
    const quick = models.find((model) => model.value === "ollama/local/second");
    const { options, defaultModel } = complexAssistantModels(settings, models, quick);
    expect(options.map((option) => option.value)).toEqual(["ollama/local/model", "ollama/local/second"]);
    expect(defaultModel).toBe(quick);
  });
});


describe("consented freeform connection", () => {
  const configured = {
    ...settings, route: "ollama/local/unavailable", acceptedConsentRevision: 2, acceptedDestination: "",
  };
  const models = connectedAssistantModels(configured);

  it("can test a replacement even when the saved quick model is unavailable", () => {
    expect(consentedFreeformConnection(configured, models)?.provider).toBe("ollama");
  });

  it.each([
    { acceptedConsentRevision: null },
    { acceptedDestination: "http://localhost:4567/v1" },
    { route: "openai/current" },
  ])("requires a matching consented freeform destination", (override) => {
    expect(consentedFreeformConnection({ ...configured, ...override }, models)).toBeUndefined();
  });
});

describe("assistant settings change notifications", () => {
  it("serializes and parses revision with visibility while accepting legacy values", () => {
    const serialized = serializeAssistantSettingsChange({ revision: 4, visible: false });
    expect(parseAssistantSettingsChange(serialized)).toEqual({ revision: 4, visible: false });
    expect(parseAssistantSettingsChange(serializeAssistantSettingsChange({ revision: 5, visible: true }))).toEqual({ revision: 5, visible: true });
    expect(parseAssistantSettingsChange("2")).toEqual({ revision: 2 });
    expect(parseAssistantSettingsChange("withdrew")).toBeNull();
    expect(parseAssistantSettingsChange(null)).toBeNull();
  });
});
