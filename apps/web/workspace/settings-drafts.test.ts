import { describe, expect, it } from "vitest";
import type { UserProfile } from "@/lib/types";
import {
  accountLabelsForSave,
  isAcceptedPreferencesSave,
  modelRoutingForm,
  reconcileModelRoutingDraft,
  reconcilePreferencesDraft,
  sameStringRecord,
} from "./settings-drafts";

const profile: UserProfile = {
  profileId: "synthetic",
  displayName: "Synthetic",
  initials: "S",
  avatarColor: "blue",
  locale: "en",
  baseCurrency: "GBP",
  timezone: "Europe/London",
  accountLabels: { A: "Invest", B: "Stocks ISA" },
  revision: 2,
  updatedAt: "2026-01-01T00:00:00Z",
};

describe("settings save reconciliation", () => {
  it.each(["", "   "])("clears a saved ISA label draft of %j alongside a display name", (label) => {
    const draft = { baseRevision: 1, name: profile.displayName, labels: { B: label } };
    const submitted = {
      values: {
        expectedRevision: 1,
        displayName: draft.name,
        accountLabels: accountLabelsForSave({ A: "Invest", ...draft.labels }),
      },
    };
    expect(isAcceptedPreferencesSave(profile, submitted)).toBe(true);
    expect(reconcilePreferencesDraft(draft, submitted, profile)).toBeUndefined();
  });

  it("keeps the rejected assignment and limits on refetch until the draft is discarded", () => {
    const conflict = {
      expectedRevision: 1, defaultRoute: "openai/mini", overrides: {},
      dailyLimitCents: 250, monthlyLimitCents: 3000,
    };
    const pending = { baseRevision: 1, daily: "2.50", defaultRoute: "openai/mini" };
    const draft = { ...pending, conflict };
    const policy = {
      revision: 2, updatedAt: profile.updatedAt, defaultRoute: "openai/nano",
      overrides: { taxonomy: "openai/nano" }, dailyLimitCents: 400, monthlyLimitCents: 4000,
    };
    const edits = { ...pending, overrides: {}, monthly: "30" };
    expect(modelRoutingForm(policy, pending, conflict)).toMatchObject(edits);
    expect(modelRoutingForm(policy, draft)).toEqual({ ...edits, activeDraft: draft });
    expect(modelRoutingForm(policy, pending).activeDraft).toBeUndefined();
    expect(modelRoutingForm(policy, undefined)).toMatchObject({
      defaultRoute: "openai/nano", overrides: policy.overrides, daily: "4", monthly: "40",
    });
  });

  it("keeps only draft fields changed during the save, including individual labels", () => {
    const submitted = {
      values: { ...profile, expectedRevision: 1 },
      timeZonePreference: "browser",
    };
    const draft = {
      baseRevision: 1,
      name: "Synthetic ",
      zone: "browser",
      labels: { A: "Invest", B: "Core ISA" },
    };

    expect(reconcilePreferencesDraft(draft, submitted, profile)).toEqual({
      baseRevision: 2, labels: { B: "Core ISA" },
    });
    expect(reconcilePreferencesDraft({ ...draft, baseRevision: 3 }, submitted, profile))
      .toEqual({ ...draft, baseRevision: 3 });
  });

  it("accepts only the next profile revision with the submitted values", () => {
    const submitted = {
      values: { displayName: profile.displayName, expectedRevision: 1 },
    };
    expect(isAcceptedPreferencesSave(profile, submitted)).toBe(true);
    expect(isAcceptedPreferencesSave({ ...profile, revision: 3 }, submitted)).toBe(false);
    expect(isAcceptedPreferencesSave({ ...profile, displayName: "Another writer" }, submitted)).toBe(false);
  });

  it("carries only in-flight routing edits onto the committed policy", () => {
    const submitted = {
      dailyLimitCents: 300,
      monthlyLimitCents: 3000,
      defaultRoute: "openai/legacy",
      overrides: { taxonomy: "openai/gpt-5", portfolio: "openai/legacy" },
      expectedRevision: 4,
    };
    const committed = {
      dailyLimitCents: 300,
      monthlyLimitCents: 3000,
      defaultRoute: "openai/gpt-5",
      overrides: { taxonomy: "openai/gpt-5", portfolio: "openai/gpt-5" },
      revision: 5,
      updatedAt: "2026-01-01T00:00:00Z",
    };
    const draft = {
      baseRevision: 4,
      defaultRoute: submitted.defaultRoute,
      overrides: { portfolio: "openai/legacy" },
    };

    expect(reconcileModelRoutingDraft(draft, submitted, committed)).toEqual({
      baseRevision: 5,
      overrides: { portfolio: "openai/gpt-5" },
    });
    const newer = { ...draft, baseRevision: 6 };
    expect(reconcileModelRoutingDraft(newer, submitted, committed)).toBe(newer);
    expect(sameStringRecord({ a: "A", b: "B" }, { b: "B", a: "A" })).toBe(true);
  });
});
