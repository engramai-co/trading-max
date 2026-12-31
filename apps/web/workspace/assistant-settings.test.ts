import { runInNewContext } from "node:vm";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AssistantSettings, UserProfile } from "@/lib/types";
import {
  OVERVIEW_LAYOUT_ACTIVE_KEY,
  OVERVIEW_LAYOUT_VERSION_PREFIX,
  overviewLayoutInitScript,
  parseOverviewLayout,
} from "@/lib/overview-layout-storage";
import {
  assistantSettingsChange,
  assistantSettingsKey,
  complexAssistantModels,
  connectedAssistantModels,
  consentedFreeformConnection,
  parseAssistantSettingsChange,
  serializeAssistantSettingsChange,
} from "./assistant-settings";
import { AssistantProvider } from "./assistant/context";
import { workspaceProfileKey, workspaceProfileQuery } from "./profile";
import { publishAssistantSettings } from "./settings-assistant";

function memoryStorage(initial: Record<string, string> = {}) {
  const store = new Map<string, string>(Object.entries(initial));
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => { store.set(key, value); },
    removeItem: (key: string) => { store.delete(key); },
    clear: () => { store.clear(); },
    key: (index: number) => [...store.keys()][index] ?? null,
    get length() { return store.size; },
  } as Storage;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const settings: AssistantSettings = {
  enabled: false, visible: true, acceptedDestination: null, acceptedConsentRevision: null, acceptedAt: null, consentRevision: 2, revision: 1, updatedAt: "",
  route: "openai/legacy", reasoning: null, shareValuationAssumptions: true, backgroundBriefsEnabled: true,
  providers: [
    { provider: "openai", label: "OpenAI", models: ["current", "standard", "pro", "max"], defaultModel: "current", complexModels: ["pro", "max"], freeformModels: false, local: false, authMethod: "api_key", baseUrl: "" },
    { provider: "ollama", label: "Ollama", models: [], defaultModel: null, freeformModels: true, local: true, authMethod: "optional_api_key", baseUrl: "" },
  ],
  integrations: [
    { provider: "openai", integrationId: "openai:default", revision: 1, lastTestStatus: "succeeded", configured: true, enabled: true, model: "current", needsSecret: false, updatedAt: "" },
    { provider: "ollama", integrationId: "ollama:default", revision: 1, configured: true, enabled: true, model: "unregistered", assistantModels: ["local/model", "local/second"], needsSecret: false, lastTestStatus: "succeeded", updatedAt: "" },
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
  it("serializes and parses full settings as well as legacy payloads", () => {
    const serialized = serializeAssistantSettingsChange({ revision: 4, visible: false });
    expect(parseAssistantSettingsChange(serialized)).toEqual({ revision: 4, visible: false });
    expect(parseAssistantSettingsChange(serializeAssistantSettingsChange({ revision: 5, visible: true }))).toEqual({ revision: 5, visible: true });
    expect(parseAssistantSettingsChange("2")).toEqual({ revision: 2 });
    expect(parseAssistantSettingsChange("withdrew")).toBeNull();
    expect(parseAssistantSettingsChange(null)).toBeNull();

    const fullSerialized = serializeAssistantSettingsChange(settings);
    expect(parseAssistantSettingsChange(fullSerialized)).toEqual({
      revision: settings.revision,
      visible: settings.visible,
      settings,
    });
  });

  it("keeps the supplemental profile fetch alive across three rapid saves and hydrates full fields", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const gate1 = deferred<UserProfile>();
    const gate2 = deferred<UserProfile>();
    const signals: AbortSignal[] = [];
    const fetchProfile = vi.fn(({ signal }: { signal: AbortSignal }) => {
      signals.push(signal);
      return signals.length === 1 ? gate1.promise : gate2.promise;
    });
    const observer = new QueryObserver(client, {
      ...workspaceProfileQuery,
      queryFn: ({ signal }) => fetchProfile({ signal }),
    });
    const unsubscribe = observer.subscribe(() => {});

    try {
      expect(fetchProfile).toHaveBeenCalledTimes(1);
      await publishAssistantSettings(client, { ...settings, visible: true, revision: 2 });
      expect(fetchProfile).toHaveBeenCalledTimes(2);
      expect(signals[0].aborted).toBe(true);
      expect(signals[1].aborted).toBe(false);

      await publishAssistantSettings(client, { ...settings, visible: false, revision: 3 });
      await publishAssistantSettings(client, { ...settings, visible: true, revision: 4 });
      expect(fetchProfile).toHaveBeenCalledTimes(2);
      expect(signals[1].aborted).toBe(false);
      expect(client.getQueryState(workspaceProfileKey)?.fetchStatus).toBe("fetching");

      const fullProfile: UserProfile = {
        profileId: "local",
        displayName: "Hydrated workspace",
        initials: "HW",
        avatarColor: "blue",
        locale: "en",
        baseCurrency: "GBP",
        timezone: "Europe/London",
        accountLabels: { A: "Broker Invest", B: "Broker ISA" },
        revision: 3,
        updatedAt: "2026-01-01T00:00:00Z",
        assistantEnabled: false,
        assistantVisible: true,
      };
      gate1.resolve({ ...fullProfile, assistantVisible: false });
      gate2.resolve(fullProfile);
      await vi.waitFor(() => {
        expect(client.getQueryData<UserProfile>(workspaceProfileKey)?.displayName).toBe("Hydrated workspace");
      });
      expect(client.getQueryData<UserProfile>(workspaceProfileKey)).toEqual(fullProfile);
      expect(client.getQueryState(workspaceProfileKey)?.fetchStatus).toBe("idle");
      expect(client.getQueryData<AssistantSettings>(assistantSettingsKey)?.revision).toBe(4);
    } finally {
      unsubscribe();
      client.clear();
    }
  });

  it("preserves latest saved visibility and confirms with server when an in-flight profile resolves stale", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const gate1 = deferred<UserProfile>();
    const gate2 = deferred<UserProfile>();
    const fullProfile: UserProfile = {
      profileId: "local",
      displayName: "Hydrated workspace",
      initials: "HW",
      avatarColor: "blue",
      locale: "en",
      baseCurrency: "GBP",
      timezone: "Europe/London",
      accountLabels: { A: "Broker Invest", B: "Broker ISA" },
      revision: 3,
      updatedAt: "2026-01-01T00:00:00Z",
      assistantEnabled: false,
      assistantVisible: false,
    };
    let reads = 0;
    const observer = new QueryObserver(client, {
      ...workspaceProfileQuery,
      queryFn: () => {
        reads++;
        if (reads === 1) return gate1.promise;
        if (reads === 2) return gate2.promise;
        return Promise.resolve({ ...fullProfile, assistantVisible: false });
      },
    });
    const unsubscribe = observer.subscribe(() => {});

    try {
      await publishAssistantSettings(client, { ...settings, visible: true, revision: 2 });
      await publishAssistantSettings(client, { ...settings, visible: false, revision: 3 });
      expect(reads).toBe(2);

      gate1.resolve(fullProfile);
      gate2.resolve({ ...fullProfile, assistantVisible: true });
      await vi.waitFor(() => {
        expect(reads).toBe(3);
      });
      expect(client.getQueryData<UserProfile>(workspaceProfileKey)).toEqual(fullProfile);
    } finally {
      unsubscribe();
      client.clear();
    }
  });

  it.each([undefined, true, false])("reconciles a missed cross-tab hide on mount with profile visibility %s", assistantVisible => {
    const prefix = OVERVIEW_LAYOUT_VERSION_PREFIX + "a".repeat(64) + ":";
    const key = prefix + "total:en:phone";
    const layout = { rows: { stocks: 4, funds: 1 }, ledger: 320 };
    const saved = { ...layout, brief: 82, briefVisible: true };
    const storage = memoryStorage({
      [OVERVIEW_LAYOUT_ACTIVE_KEY]: prefix,
      [key]: JSON.stringify(saved),
      [assistantSettingsChange]: JSON.stringify({ revision: 2, visible: false }),
    });
    vi.stubGlobal("localStorage", storage);
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("window", Object.assign(new EventTarget(), { HTMLIFrameElement: class {} }));
    vi.stubGlobal("document", new EventTarget());
    const client = new QueryClient({ defaultOptions: { queries: { enabled: false } } });
    if (assistantVisible !== undefined) client.setQueryData(workspaceProfileKey, { assistantVisible });
    const root = createRoot({
      nodeType: 1, tagName: "DIV", addEventListener: vi.fn(), ownerDocument: document,
    } as unknown as Element);
    try {
      act(() => root.render(createElement(QueryClientProvider, { client }, createElement(AssistantProvider, null, null))));
      expect(parseOverviewLayout(storage.getItem(key))).toEqual(assistantVisible === false ? layout : saved);
    } finally {
      act(() => root.unmount());
      client.clear();
    }
  });

  it("clears v3 overview brief layout before overviewLayoutInitScript runs after hiding MaxAI", async () => {
    const scope = "a".repeat(64);
    const prefix = OVERVIEW_LAYOUT_VERSION_PREFIX + scope + ":";
    const key = prefix + "total:en:desktop";
    const storage = memoryStorage({
      "trading_max-locale": "en",
      [OVERVIEW_LAYOUT_ACTIVE_KEY]: prefix,
      [key]: JSON.stringify({
        rows: { stocks: 4, funds: 1 },
        ledger: 320,
        brief: 82,
        briefVisible: true,
      }),
    });
    vi.stubGlobal("localStorage", storage);
    const client = new QueryClient();

    await publishAssistantSettings(client, { ...settings, visible: false, revision: 3 }, scope);
    expect(parseAssistantSettingsChange(storage.getItem(assistantSettingsChange))).toMatchObject({
      revision: 3,
      visible: false,
    });
    expect(parseOverviewLayout(storage.getItem(key))).toEqual({
      rows: { stocks: 4, funds: 1 },
      ledger: 320,
    });

    const properties = new Map<string, string>();
    runInNewContext(overviewLayoutInitScript(scope), {
      JSON,
      location: { pathname: "/", search: "" },
      navigator: { onLine: true },
      URLSearchParams,
      matchMedia: () => ({ matches: false }),
      sessionStorage: memoryStorage(),
      localStorage: storage,
      document: {
        documentElement: {
          setAttribute: () => {},
          style: { setProperty: (name: string, value: string) => properties.set(name, value) },
        },
      },
    });
    expect(properties.get("--mx-boot-ledger-height")).toBe("320px");
    expect(properties.has("--mx-boot-brief-size")).toBe(false);
    expect(properties.has("--mx-boot-brief-display")).toBe(false);
  });
});
