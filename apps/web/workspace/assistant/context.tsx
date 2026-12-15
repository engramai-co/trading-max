"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type Dispatch, type ReactNode, type SetStateAction } from "react";
import { clearOverviewBriefLayout } from "@/lib/overview-layout-storage";
import { useSnapshotCacheScope } from "@/ui/snapshot-cache-provider";
import { profileFreshFor, useWorkspaceProfile, workspaceProfileKey, workspaceProfileQuery } from "../profile";
import { api } from "../data";
import { withTimeoutSignal } from "../abort";
import { assistantSettingsChange, assistantSettingsKey, assistantStatusKey, parseAssistantSettingsChange, type AssistantSettingsNotification } from "../assistant-settings";
import type { AssistantSettings, AssistantStatus, UserProfile } from "@/lib/types";
import type { Reading } from "./evidence";

export type TurnObservation = {
  kind: string;
  evidenceId?: string;
  key?: string;
  field?: string;
  date?: string;
  end?: string;
  instant?: string;
  side?: "buy" | "sell";
  ordinal?: number;
};

export type PageTurnContext = {
  page: string;
  scope?: string;
  range?: string;
  start?: string;
  end?: string;
  benchmark?: string;
  ticker?: string;
  listing?: string;
  publishedSeriesId?: string;
  lens?: string;
  indexId?: string;
  market?: string;
  horizon?: string;
  habit?: string;
  snapshotId?: string;
  observation?: TurnObservation;
};
export type ResearchTurnContext = Pick<
  PageTurnContext,
  "ticker" | "listing" | "publishedSeriesId" | "lens" | "range" | "start" | "end" | "indexId"
>;
type ResearchChartLens = "overview" | "technical";
type ResearchChartWindowDetails = {
  publishedSeriesId?: string;
  start?: string;
  end?: string;
};
export type ResearchChartWindow = {
  identity: string;
  range: string;
  snapshotId?: string;
  publishedSeriesId?: string;
  start?: string;
  end?: string;
};
export type ResearchChartWindows = Partial<Record<ResearchChartLens, ResearchChartWindow>>;
const LISTING_PATTERN = /^[A-Za-z0-9]{1,12}:[A-Za-z0-9^=._-]{1,32}$/;
const SERIES_PATTERN = /^[0-9a-f]{20}$/;
const DAY_PATTERN = /^\d{4}-\d{2}-\d{2}$/;

export function mergeResearchChartWindow(
  pageContext: PageTurnContext | null,
  researchChartWindows: ResearchChartWindows,
): PageTurnContext | null {
  if (!pageContext || pageContext.page !== "research" || pageContext.observation) return pageContext;
  const chartLens = pageContext.lens === "overview" || pageContext.lens === "technical" ? pageContext.lens : null;
  if (!chartLens) return pageContext;
  const chartWindow = researchChartWindows[chartLens];
  const identity = pageContext.indexId || pageContext.ticker;
  if (!chartWindow || !identity || chartWindow.identity !== identity) return pageContext;
  if (!chartWindow.snapshotId) return pageContext;
  if (pageContext.snapshotId === chartWindow.snapshotId) {
    return {
      ...pageContext,
      ...(chartWindow.range && !pageContext.range ? { range: chartWindow.range } : {}),
      ...(chartWindow.publishedSeriesId && !pageContext.publishedSeriesId
        ? { publishedSeriesId: chartWindow.publishedSeriesId } : {}),
      ...(chartWindow.start && chartWindow.end && !pageContext.start && !pageContext.end
        ? { start: chartWindow.start, end: chartWindow.end } : {}),
    };
  }
  if (pageContext.indexId) return pageContext;
  const chartContext: PageTurnContext = {
    ...pageContext,
    snapshotId: chartWindow.snapshotId,
  };
  delete chartContext.listing;
  delete chartContext.range;
  delete chartContext.publishedSeriesId;
  delete chartContext.start;
  delete chartContext.end;
  if (chartWindow.range) chartContext.range = chartWindow.range;
  if (chartWindow.publishedSeriesId) chartContext.publishedSeriesId = chartWindow.publishedSeriesId;
  if (chartWindow.start && chartWindow.end) {
    chartContext.start = chartWindow.start;
    chartContext.end = chartWindow.end;
  }
  return chartContext;
}

export type RoleCard = {
  role: string; title: string; object: string; questions: readonly string[]; reading?: Reading | null;
  status?: string; context?: Record<string, unknown>;
  pendingBinding?: boolean;
  origin?: { page: string; search: string; snapshotId?: string; research?: ResearchTurnContext };
};
const statusFreshFor = 30_000;
type Handoff = { card: RoleCard; draft: string; sequence: number; touch: boolean };
type AssistantState = {
  visible: boolean; open: boolean; ready: boolean; chatReady: boolean; pending: boolean; suspended: boolean; consented: boolean; code: string | null; retryStatus: () => void; model: string | null; toggle: () => void; close: () => void;
  closeForCitation: () => void; consumeCitationDismissal: () => boolean;
  pageCard: RoleCard | null; setPageCard: (card: RoleCard | null) => void;
  pageContext: PageTurnContext | null;
  setPageContext: Dispatch<SetStateAction<PageTurnContext | null>>;
  researchChartWindows: ResearchChartWindows;
  setResearchChartWindows: Dispatch<SetStateAction<ResearchChartWindows>>;
  continueInSidebar: (card: RoleCard, draft?: string) => void; handoff: Handoff | null;
};
const Context = createContext<AssistantState | null>(null);
export function useOptionalAssistant() {
  return useContext(Context);
}
export function useAssistant() {
  const value = useContext(Context);
  if (!value) throw new Error("Missing assistant workspace");
  return value;
}
export function usePageRole(card: RoleCard | null, register = true) {
  const { setPageCard } = useAssistant();
  useEffect(() => {
    if (!register) return;
    setPageCard(card);
    return () => setPageCard(null);
  }, [setPageCard, card, register]);
}
export function useAssistantPageContext({
  page, scope, range, start, end, benchmark, ticker, listing, publishedSeriesId, lens, indexId, market, horizon, habit, snapshotId,
  observation,
}: PageTurnContext, register = true) {
  const { kind, evidenceId, key, field, date, end: observationEnd, instant, side, ordinal } = observation ?? {};
  const setPageContext = useOptionalAssistant()?.setPageContext;
  const safeListing = listing && LISTING_PATTERN.test(listing) ? listing.toUpperCase() : undefined;
  const safeSeries = publishedSeriesId && SERIES_PATTERN.test(publishedSeriesId) ? publishedSeriesId : undefined;
  const safeDates = start && end && DAY_PATTERN.test(start) && DAY_PATTERN.test(end) && start <= end;
  useEffect(() => {
    if (!register || !setPageContext) return;
    const selection = {
      page, scope, range,
      start: safeDates ? start : undefined,
      end: safeDates ? end : undefined,
      benchmark, ticker,
      listing: safeListing,
      publishedSeriesId: safeSeries,
      lens, indexId, market, horizon, habit, snapshotId,
      observation: kind ? { kind, evidenceId, key, field, date, end: observationEnd, instant, side, ordinal } : undefined,
    };
    setPageContext(selection);
    return () => setPageContext(current => current === selection ? null : current);
  }, [setPageContext, register, page, scope, range, start, end, safeDates, benchmark, ticker,
    safeListing, safeSeries, lens, indexId, market, horizon, habit, snapshotId,
    kind, evidenceId, key, field, date, observationEnd, instant, side, ordinal]);
}

export function useResearchChartWindow(
  identity: string,
  lens: ResearchChartLens,
  range: string,
  snapshotId?: string,
  details?: ResearchChartWindowDetails,
) {
  const setResearchChartWindows = useOptionalAssistant()?.setResearchChartWindows;
  const publishedSeriesId = details?.publishedSeriesId && SERIES_PATTERN.test(details.publishedSeriesId)
    ? details.publishedSeriesId : undefined;
  const start = details?.start && DAY_PATTERN.test(details.start) ? details.start : undefined;
  const end = details?.end && DAY_PATTERN.test(details.end) ? details.end : undefined;
  const validDates = Boolean(start && end && start <= end);
  useEffect(() => {
    if (!setResearchChartWindows || !identity || !range) return;
    const window: ResearchChartWindow = {
      identity,
      range,
      snapshotId,
      ...(publishedSeriesId ? { publishedSeriesId } : {}),
      ...(validDates ? { start, end } : {}),
    };
    setResearchChartWindows(current => ({ ...current, [lens]: window }));
    return () => setResearchChartWindows(current =>
      current[lens] === window ? { ...current, [lens]: undefined } : current);
  }, [setResearchChartWindows, identity, lens, range, snapshotId, publishedSeriesId, start, end, validDates]);
}

export function AssistantProvider({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const profile = useWorkspaceProfile();
  const client = useQueryClient();
  const overviewScope = useSnapshotCacheScope();
  const [pageCard, setPageCard] = useState<RoleCard | null>(null);
  const [pageContext, setPageContext] = useState<PageTurnContext | null>(null);
  const [researchChartWindows, setResearchChartWindows] = useState<ResearchChartWindows>({});
  const [handoff, setHandoff] = useState<Handoff | null>(null);
  const nextHandoffSequence = useRef(0);
  const touchInput = useRef(false);
  useEffect(() => {
    const pointerdown = (event: PointerEvent) => { touchInput.current = event.pointerType === "touch"; };
    const keydown = () => { touchInput.current = false; };
    window.addEventListener("pointerdown", pointerdown, true);
    window.addEventListener("keydown", keydown, true);
    return () => {
      window.removeEventListener("pointerdown", pointerdown, true);
      window.removeEventListener("keydown", keydown, true);
    };
  }, []);
  const settings = useQuery<AssistantSettings>({
    queryKey: assistantSettingsKey, queryFn: ({ signal }) => api("/settings/assistant", { signal }), enabled: false,
  });
  const visible = profile.data?.assistantVisible === true;
  const effectiveOpen = visible && open;
  if (!visible && open) setOpen(false);
  if (!visible && handoff) setHandoff(null);
  const nextRevision = useRef(0);
  const [externalRevision, setExternalRevision] = useState(0);
  const [confirmedRevision, setConfirmedRevision] = useState(0);
  const waitingForConsent = confirmedRevision !== externalRevision;
  const legacyConsent = settings.data && settings.data.enabled && settings.data.acceptedConsentRevision === settings.data.consentRevision;
  const optedIn = profile.data?.assistantEnabled ?? (externalRevision === 0 ? legacyConsent : undefined);
  const checkStatus = visible && !waitingForConsent && (optedIn === true ||
    (externalRevision === 0 && optedIn === undefined && effectiveOpen && !profile.isPending));
  const status = useQuery({ queryKey: [...assistantStatusKey, settings.data?.revision ?? null, externalRevision],
    queryFn: ({ signal }) => withTimeoutSignal(signal, 4000, (combined) =>
      api<AssistantStatus>("/assistant/status", { signal: combined, priority: "low" })),
    enabled: checkStatus, staleTime: statusFreshFor, retry: false, networkMode: "always",
  });
  const statusCurrent = checkStatus && !status.isError;
  const chatReady = statusCurrent && status.data?.ready === true;
  const ready = statusCurrent && (status.data?.quickReady ?? status.data?.ready ?? false);
  const consentDenied = optedIn === false || status.data?.code === "assistant_disabled" || status.data?.code === "assistant_consent_required";
  const suspended = !chatReady && (waitingForConsent || !consentDenied);
  const code = optedIn === false ? "assistant_disabled" : status.data?.code ?? null;
  const confirmConsent = useCallback(async (announced?: AssistantSettingsNotification | null) => {
    const revision = ++nextRevision.current;
    setExternalRevision(revision);
    const announcedVisible = announced?.visible;
    const announcedSettings = announced?.settings;
    const hideImmediately = () => {
      client.setQueryData<UserProfile>(workspaceProfileKey, previous =>
        previous?.assistantVisible ? { ...previous, assistantVisible: false } : previous,
      );
    };
    const applyAnnouncedSettings = () => {
      if (announcedSettings) {
        client.setQueryData<AssistantSettings>(assistantSettingsKey, previous =>
          !previous || announcedSettings.revision >= previous.revision ? announcedSettings : previous,
        );
      } else if (announcedVisible === false) {
        client.setQueryData<AssistantSettings>(assistantSettingsKey, previous =>
          previous?.visible ? { ...previous, visible: false } : previous,
        );
      }
    };
    if (announcedVisible === false) {
      setOpen(false);
      setHandoff(null);
      hideImmediately();
      clearOverviewBriefLayout(overviewScope);
    }
    applyAnnouncedSettings();
    await Promise.all([
      client.cancelQueries({queryKey:assistantStatusKey}),
      client.cancelQueries({queryKey:["assistant-conversations"]}),
      client.cancelQueries({queryKey:["assistant-reading"]}),
      client.cancelQueries({queryKey:workspaceProfileKey, exact:true}),
      ...(announced !== undefined ? [client.cancelQueries({queryKey:assistantSettingsKey, exact:true})] : []),
    ]);
    if (revision !== nextRevision.current) return;
    if (announcedVisible === false) hideImmediately();
    applyAnnouncedSettings();
    if (announced !== undefined && !announcedSettings) {
      void client.invalidateQueries({queryKey:assistantSettingsKey, exact:true});
    }
    const fresh = await client.query({...workspaceProfileQuery, staleTime:0}).catch(() => null);
    if (revision !== nextRevision.current || typeof fresh?.assistantEnabled !== "boolean") return;
    setConfirmedRevision(revision);
    if (announced === undefined) {
      void client.invalidateQueries({queryKey:assistantSettingsKey, exact:true});
    }
  }, [client, overviewScope]);
  const revalidate = useCallback(() => {
    if (waitingForConsent) {
      if (!profile.isFetching) void confirmConsent();
      return;
    }
    const now = Date.now();
    if (now - profile.dataUpdatedAt >= profileFreshFor) {
      void client.invalidateQueries({queryKey:workspaceProfileKey, exact:true});
    }
    if (checkStatus && now - status.dataUpdatedAt >= statusFreshFor) {
      void client.invalidateQueries({queryKey:assistantStatusKey}, {cancelRefetch:false});
    }
  }, [client, profile.dataUpdatedAt, profile.isFetching, checkStatus, status.dataUpdatedAt, waitingForConsent, confirmConsent]);
  useEffect(() => {
    const visible = () => { if (document.visibilityState === "visible") revalidate(); };
    const changed = (event: StorageEvent) => {
      if (event.key !== assistantSettingsChange) return;
      void confirmConsent(parseAssistantSettingsChange(event.newValue));
    };
    window.addEventListener("storage", changed);
    window.addEventListener("focus", visible);
    document.addEventListener("visibilitychange", visible);
    return () => {
      window.removeEventListener("storage", changed);
      window.removeEventListener("focus", visible);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [revalidate, confirmConsent]);
  const citationDismissed = useRef(false);
  const close = useCallback(() => { citationDismissed.current = false; setOpen(false); }, []);
  const closeForCitation = useCallback(() => { citationDismissed.current = true; setOpen(false); }, []);
  const consumeCitationDismissal = useCallback(() => {
    const dismissed = citationDismissed.current;
    citationDismissed.current = false;
    return dismissed;
  }, []);
  const toggle = useCallback(() => { if (open) close(); else { revalidate(); setOpen(true); } }, [open, close, revalidate]);
  function retryStatus() {
    if (waitingForConsent) void confirmConsent();
    else if (checkStatus) void status.refetch();
    else void profile.refetch();
  }
  function continueInSidebar(card: RoleCard, draft = "") {
    if (!ready && !chatReady) return;
    revalidate();
    const page = location.pathname.slice(1) || "overview";
    const origin = card.origin ?? {page, search: location.search, snapshotId: card.reading?.snapshotId ?? undefined};
    const touch = touchInput.current;
    const sequence = ++nextHandoffSequence.current;
    setHandoff({ card: {...card, origin}, draft, sequence, touch });
    setOpen(true);
  }
  const resolvedPageContext = useMemo<PageTurnContext | null>(
    () => mergeResearchChartWindow(pageContext, researchChartWindows),
    [pageContext, researchChartWindows],
  );
  const pending = profile.isPending ||
    (visible && ((waitingForConsent && !profile.isError) || (checkStatus && (status.isPending || status.isFetching))));
  return <Context.Provider value={{ visible, open: effectiveOpen, ready, chatReady, suspended, consented: visible && !waitingForConsent && optedIn === true && !consentDenied, retryStatus, pending, model: chatReady ? status.data?.complexModel ?? status.data?.model ?? null : null, code, toggle, close, closeForCitation, consumeCitationDismissal, pageCard, setPageCard, pageContext: resolvedPageContext, setPageContext, researchChartWindows, setResearchChartWindows, continueInSidebar, handoff: visible ? handoff : null }}>
    {children}
  </Context.Provider>;
}
