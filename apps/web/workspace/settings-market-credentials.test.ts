import { MutationObserver, QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { indexDataMutation } from "./settings-index-data";
import { alpacaKeyMutations } from "./settings-market-data";
import { settingsKey } from "./settings-query";

const candidate = { apiKeyId: "synthetic-key-id", secretKey: "synthetic-secret" };
const validationToken = "synthetic-receipt";

function expectNoCredentials(client: QueryClient) {
  const saved = JSON.stringify([
    ...client.getMutationCache().getAll().map(mutation => mutation.state),
    ...client.getQueryCache().getAll().map(query => query.state),
  ]);
  for (const value of [...Object.values(candidate), validationToken]) expect(saved).not.toContain(value);
}

afterEach(() => vi.unstubAllGlobals());

it("keeps Alpaca keys and the validation receipt out of query and mutation state", async () => {
  const client = new QueryClient();
  client.setQueryData(settingsKey, { integrations: [] });
  const validated = vi.fn();
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json({ validationToken }))
    .mockResolvedValueOnce(Response.json({ integrationId: "synthetic-alpaca", provider: "alpaca" })));
  const test = alpacaKeyMutations(client, candidate, null, validated).test;
  await new MutationObserver(client, test).mutate(undefined);
  expect(validated).toHaveBeenCalledWith(validationToken);
  expectNoCredentials(client);
  const save = alpacaKeyMutations(client, candidate, validationToken, validated).save;
  await new MutationObserver(client, save).mutate(undefined);
  expect(client.getQueryData(settingsKey)).toMatchObject({ integrations: [{ integrationId: "synthetic-alpaca" }] });
  expectNoCredentials(client);
  client.clear();
});

it("keeps the EODHD key and receipt out of mutation state after saving and enabling", async () => {
  const client = new QueryClient();
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json({ validationToken }))
    .mockResolvedValueOnce(Response.json({ enabled: false }))
    .mockResolvedValueOnce(Response.json({ enabled: true })));
  const commit = new MutationObserver(client, indexDataMutation(candidate.secretKey, false));
  await commit.mutate("save");
  expectNoCredentials(client);
  await commit.mutate("enable");
  expectNoCredentials(client);
  client.clear();
});
