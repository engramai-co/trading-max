"use client";

import { metricGridClass, textLinkClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { WorkspaceDialog } from "./overlay";
import { FieldError } from "@/components/ui/field";
import { TextareaField } from "@/components/ui/form-field";
import { NumericInput } from "@/components/ui/numeric-input";
import { useBuildNavigationGuard } from "@/ui/publication-provider";
import { evidenceDotClass, financialTableClass, researchUnitClass } from "./research-styles";
import type { ResearchLensSnapshot } from "@/lib/types";
import { useDebouncedValue } from "@/lib/hooks";
import { Button, buttonVariants } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { CircleAlert, Lock, LockOpen, RotateCw } from "lucide-react";
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal, flushSync } from "react-dom";
import { useRetainedResult } from "./retained-result";
import { useLocale } from "@/components/locale-provider";
import type { DraftActions, DraftView } from "./valuation-draft-editor";
import { useAssistant } from "./assistant/context";
import { draftBlockMessage, inputKey, reverseDraftBlock, type DraftReview } from "./valuation-draft";
import { evidenceNoticesQuery, noticeKinds, predatesNotice, shownEvidence, useEvidenceNotice, useEvidenceSeen } from "./evidence-notices";
import { ValuationScenarioComparison } from "./valuation-scenario-comparison";
import type { InputField } from "./valuation-maintenance";
import { quoteValue } from "./financial-values";
import {
  ApiError,
  api,
  compact,
  jsonRequest,
  number,
  object,
  objects,
  percent,
  str,
} from "@/workspace/data";
import { formatCurrency } from "@/ui/formatters";
import { numeric } from "@/lib/numeric";
import {
  Empty,
  Facts,
  Metric,
  Panel,
  Pending,
  QueryError,
  QueryReadStatus,
  Segments,
  Tag,
  useCopy,
} from "./foundation";
import type { Preview, ScenarioInput } from "./research-facts";
import type { ResearchPrice } from "./research-price-basis";
import {
  FilingMultiples,
  ModelAlternatives,
} from "./research-valuation-context";
import { GrowthContext, ValuationSensitivity, ValuationWorksheet } from "./research-valuation-detail";
import { researchLensQuery } from "./research-queries";
import { forecastPeriodLabel } from "./research-forecasts";
import { useRouteState } from "./route-state";
import { ResearchReading, valuationSections } from "./research-reading";
import { ValuationReadout, type ModelReading } from "./research-valuation-readout";
import { PeHistoryChart } from "./research-pe-history";
import {
  editorIdentity,
  loadedValuationQuery,
  previewRequest,
  sortedLocks,
  valuationDefaultsQuery,
  valuationMaintenanceQuery,
  valuationPreviewQuery,
  workbenchState,
  type LockedInput,
} from "./valuation-queries";
import { SelectPicker } from "./picker";
import { draftStatusClass, valuationSummaryClass } from "./valuation-styles";

type DraftModule = typeof import("./valuation-draft-editor");
type EvidenceModule = typeof import("./valuation-maintenance");
const emptyReview: DraftView = {draft:null, error:null, stale:false, phase:null, cancelled:false};

const keys = ["bear", "base", "bull"] as const;
type Scenarios = Record<string, ScenarioInput>;
type EditorValues = { inputs: Scenarios; references: NonNullable<Preview["references"]> };
type ManualChanges = { fields: Record<string, Partial<ScenarioInput>>; references: EditorValues["references"] };
const fieldOf = Object.fromEntries(Object.entries(inputKey).map(([field, key]) => [key, field])) as
  Record<keyof ScenarioInput, InputField>;

function assumptionValue(raw: string | number, { min, max }: { min: number; max: number }) {
  const value = numeric(raw);
  return value !== null && value >= min && value <= max ? value : null;
}

function initialValues(preview: Preview, changes?: ManualChanges): EditorValues {
  const inputs = Object.fromEntries(keys.map(key => [key, { ...preview.scenarios[key].inputs, ...changes?.fields[key] }]));
  const references = (preview.references ?? []).filter(r => changes?.fields[r.scenario]?.revenueCagr === undefined);
  return { inputs, references: [...references, ...(changes?.references ?? [])] };
}

function modelMethodology(initial: Preview, t: ReturnType<typeof useCopy>) {
  return initial.formulaVersion === "equity-proxy-projection-v1"
    ? t("保存的公式按三年调整利润率，股数按年度股数变化调整。", "The saved formula moves margin to its target over three years and applies the assumed annual share-count change.")
    : initial.basis.family === "residual-income"
    ? t(
        "期初普通股每股净资产加上剩余收益现值。ROE 逐年回归股权成本，期末按市净率结算。",
        "Starting common book value plus discounted residual earnings. ROE fades to the cost of equity and the terminal price uses P/B.",
      )
    : initial.basis.family === "net-income"
      ? t(
          "以普通股净利润作为收益代理。客户资金进出不计入估值。",
          "Common earnings proxy the amount available to shareholders. Client cash movements are excluded.",
        )
      : t(
          "经营现金流减资本开支，按股权成本折现。现金不足时按起始股价发行新股，后续收益由更多股份分摊。",
          "Operating cash flow less capital expenditure is discounted at the cost of equity. Burn beyond opening cash is financed by shares issued at the starting price.",
        );
}

function statementPeriod(result: Preview, data: ResearchLensSnapshot, t: ReturnType<typeof useCopy>) {
  const referencePeriod = data.financialFacts?.periods.find(
    (p) => p.id === (result.basis.periodId ?? data.financialFacts?.latestTtm),
  );
  const choice = result.basis.periodChoice;
  const label = choice === "previous-four-quarters" ? t("上个完整四季", "Earlier complete four quarters")
    : choice === "latest-fiscal-year" ? t("上一财年", "Last fiscal year")
      : choice === "previous-fiscal-year" ? t("较早完整财年", "Earlier complete fiscal year")
        : referencePeriod?.label;
  const end = referencePeriod?.actualEnd ?? referencePeriod?.providerEnd ?? result.basis.periodId?.split(":")[1];
  return [label, end, result.basis.currency].filter(Boolean).join(" · ");
}

/** The sector templates' published names (the API's profile labels). */
const sectorTemplates: Record<string, readonly [string, string]> = {
  semiconductors: ["半导体", "Semiconductors"],
  software: ["软件", "Software"],
  hardware: ["硬件", "Hardware"],
  "power-industrial": ["电力与工业", "Power & industrials"],
  financial: ["金融", "Financials"],
  "consumer-internet": ["消费与互联网", "Consumer & internet"],
  default: ["通用", "General"],
};

/** Where a model's starting assumptions come from. */
function assumptionSource(initial: Preview, t: ReturnType<typeof useCopy>) {
  return initial.defaultSource === "saved-model"
    ? t("上次保存的模型", "Last saved model")
    : initial.defaultSource === "sector-template"
      ? t("板块情景模板", "Sector scenario template")
      : initial.defaultSource === "configured-scenarios"
        ? t("已配置的假设", "Configured assumptions")
        : t("模型初始假设", "Initial assumptions");
}

export function ValuationWorkbench({
  data,
  revision,
  publication,
  price,
}: {
  data: ResearchLensSnapshot;
  revision?: string | null;
  publication?: string | null;
  price?: ResearchPrice;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const client = useQueryClient();
  const [family, setFamily] = useState<Preview["basis"]["family"]>();
  const query = useQuery(valuationDefaultsQuery(data, price, family));
  // Once this research has a preview, a failed refresh keeps it and its editor.
  const loaded = useQuery(loadedValuationQuery(data, family));
  const state = workbenchState(query, loaded.data);
  const [dirty, setDirty] = useState(false);
  const [reload, setReload] = useState(0);
  const [recovered, setRecovered] = useState<{ id: string; changes: ManualChanges }>();
  const retained = useRetainedResult(state.view === "editor" ? state.preview : undefined, Object.is,
    (next, previous) => !dirty || next.basis.ticker !== previous.basis.ticker || editorIdentity(next) === editorIdentity(previous));
  const preview = retained?.basis.ticker === data.ticker && (!family || retained.basis.family === family)
    ? retained : undefined;
  const [reading, setReading] = useState<ModelReading>();
  const reverseOnly = preview?.reverseMetric === "year-five-revenue";
  // Keep the previous layout while a new family loads, so its selector stays in view.
  // Only the requested family's values and controls are available to the reader.
  const switching = !preview && state.view === "pending" && retained?.basis.ticker === data.ticker;
  const model = preview ?? (switching ? retained : undefined);
  const editor = model?.reverseMetric === "year-five-revenue" ? undefined : model;
  const methodology = editor && modelMethodology(editor, t);
  // The source stays in view beside the assumptions; per-field sources remain in their detail.
  const template = editor?.defaultSource === "sector-template"
    ? sectorTemplates[str(data.valuation?.assumptions?.profile)] : undefined;
  const source = editor && [assumptionSource(editor, t), template && t(...template)].filter(Boolean).join(" · ");
  const selector = useRef<HTMLButtonElement>(null);
  const position = useRef<{ selectorTop: number } | { scrollY: number } | null>(null);
  useLayoutEffect(() => {
    const input = selector.current;
    const saved = position.current;
    if (!saved || !input) return;
    if (document.activeElement === input) {
      if ("selectorTop" in saved) {
        window.scrollBy({ top: input.getBoundingClientRect().top - saved.selectorTop, behavior: "instant" });
      } else {
        // WebKit can clamp the reader's scroll position while replacing the results.
        window.scrollTo({ top: saved.scrollY, behavior: "instant" });
      }
    }
    if (!switching || document.activeElement !== input) {
      position.current = null;
      return;
    }
    const alignedY = window.scrollY;
    const recordScroll = () => {
      if (window.scrollY !== alignedY || (position.current && "scrollY" in position.current))
        position.current = { scrollY: window.scrollY };
    };
    window.addEventListener("scroll", recordScroll, { passive: true });
    return () => window.removeEventListener("scroll", recordScroll);
  }, [family, model, switching]);
  const [output, setOutput] = useState<HTMLDivElement | null>(null);
  const [reference, setReference] = useState<HTMLDivElement | null>(null);
  const currentReading = reading?.initial === preview ? reading : undefined;
  const chooser = (
    <SelectPicker
      ref={selector}
      label={t("估值模型", "Valuation model")}
      value={family ?? preview?.basis.family ?? null}
      placeholder={t("自动选择", "Automatic")}
      options={[
        { value: "cash-flow", label: t("股权现金流", "Equity cash flow") },
        { value: "net-income", label: t("净利润", "Net income") },
        { value: "residual-income", label: t("剩余收益", "Residual income") },
      ]}
      onSelect={(value) => {
        const choice = value as Preview["basis"]["family"];
        if (choice === family) return;
        if (choice === preview?.basis.family) {
          // Confirming the displayed family keeps the current basis and editor. Future
          // refreshes use the explicit family and the original preview's freshness.
          if (query.data?.basis.family === choice && !query.isError && !query.isPlaceholderData) {
            client.setQueryData(valuationDefaultsQuery(data, price, choice).queryKey,
              {...query.data, familySelection:"override"}, {updatedAt:query.dataUpdatedAt});
          }
        } else {
          position.current = selector.current ? { selectorTop: selector.current.getBoundingClientRect().top } : null;
          setDirty(false);
          setRecovered(undefined);
        }
        setFamily(choice);
      }}
    />
  );
  const reason = query.error instanceof ApiError && query.error.status === 422 ? query.error.message : null;
  const {consented: enabled} = useAssistant();
  const [module, setModule] = useState<DraftModule | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let active = true;
    void import("./valuation-draft-editor").then(next => { if (active) setModule(next); });
    return () => { active = false; };
  }, [enabled]);
  const draftModule = enabled ? module : null;
  const [draftAction, setDraftAction] = useState<HTMLSpanElement | null>(null);
  // Comparing a saved version with new evidence is deterministic: it needs no MaxAI consent.
  const [evidenceAction, setEvidenceAction] = useState<HTMLSpanElement | null>(null);
  const block = reason ?? (preview && reverseDraftBlock(preview));

  const blockedMessage = block && draftBlockMessage(block, t, "complete-ttm-currency-and-share-count-required");
  const shareReason = reason === "listed-share-unit-unverified" || reason === "receipt-ratio-unverified"
    ? blockedMessage ?? undefined : undefined;

  return <ResearchReading parameter="valuationView" sections={editor ? valuationSections : valuationSections.slice(0, 2)}>
    <ValuationReadout data={data} preview={preview} reading={currentReading}
      withheldReason={preview ? undefined : shareReason}
      retry={query.isError ? query.refetch : undefined} refreshing={query.isFetching} />
    <div id="research-history">
      <PeHistoryChart key={data.ticker} trailing={data.trailingPeHistory} forward={data.forwardPeHistory}
        sales={<FilingMultiples data={data} price={price} mode="ps" />}
        disclosure={<FilingMultiples data={data} price={price} mode="pe" />} />
    </div>
    <div id="research-scenario" className={editor ? [
      "mx-model-workbench [align-items:start] grid-cols-[minmax(0,1fr)_minmax(0,1fr)]",
      "[@container_research-reading_(max-width:920px)]:grid-cols-1",
      "[@container_research-reading_(min-width:921px)]:data-draft-enabled:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]",
      "data-switching:[&_:is(.mx-model-output,.mx-model-reference-grid,.mx-model-fields>*,.mx-model-inputs_.mx-info,.mx-model-inputs_.mx-model-jump)]:invisible",
    ].join(" ") : undefined}
      data-draft-enabled={enabled || undefined} aria-busy={switching || currentReading?.busy} data-switching={switching || undefined}>
      {editor && <div className="mx-model-output col-span-full grid min-w-0 gap-[20px]
        [@media(max-width:700px)]:[&_.mx-metric-grid-three]:grid-cols-2
        [@container_research-reading_(min-width:921px)]:[.mx-model-workbench[data-draft-enabled]_&]:[grid-column:1]" ref={setOutput} inert={switching} />}
      <Panel title={editor ? t("调整假设", "Adjust assumptions") : t("情景模型", "Scenario model")}
        id="valuation-assumptions" className="mx-model-inputs static top-[20px] scroll-mt-[20px]
          [@container_research-reading_(min-width:921px)]:[.mx-model-workbench[data-draft-enabled]_&]:[&>.mx-panel-heading]:gap-x-[4px]" help={methodology}
        action={<div className="flex flex-wrap items-center gap-mx-xs">
          {source && <span className={researchUnitClass + " mx-assumption-source"}>{source}</span>}
          {editor && <span ref={setEvidenceAction} className="contents" />}
          {enabled && <span className="mx-valuation-draft-action [@container_research-reading_(min-width:921px)]:inline-grid
            [@container_research-reading_(min-width:921px)]:justify-items-end [@container_research-reading_(min-width:921px)]:[&>*]:[grid-area:1/1]" ref={setDraftAction}>
            {!editor && block && <Button variant="secondary" disabled aria-describedby="valuation-draft-block">{t("✦ 起草", "✦ Draft")}</Button>}
          </span>}
          {editor && <a href="#valuation-results" data-slot="button"
            className={cn(buttonVariants({ variant: "ghost" }), "mx-model-jump hidden [@media(max-width:1100px)]:inline-flex px-1 text-xs")}>{t("查看结果", "View results")}</a>}
        </div>}>
        <QueryReadStatus key={family} label={t("估值模型", "Valuation model")} failed={!reason && state.view === "error"} ready={!!preview && state.view !== "error"} error={query.error} />
      {chooser}
        {editor ? <div className="mx-model-fields contents" inert={switching}>
          <ModelEditor key={reload + editorIdentity(editor)}
            requestedFamily={family} currentBasis={state.view === "editor" && !query.isError ? state.preview.id : null}
            draftAction={!switching && draftModule ? draftAction : null} draftModule={draftModule} defaultBlock={block ?? null}
            evidenceAction={!switching ? evidenceAction : null}
            recovered={recovered?.id === editor.id ? recovered.changes : undefined}
            reloadBasis={async changes => {
              const result = await query.refetch();
              if (result.isSuccess) {
                const next = result.data;
                setRecovered(next.basis.ticker === editor.basis.ticker && next.basis.family === editor.basis.family
                  ? { id: next.id, changes } : undefined);
                setDirty(false);
                setReload(n => n + 1);
              }
            }}
            publication={publication ?? data.runId} initial={editor} output={output} referencePanel={reference}
            onDirty={setDirty} onReading={setReading} data={data} revision={revision}
            methodology={methodology} refreshing={query.isFetching}
            onRetry={query.isError ? () => void query.refetch() : undefined} />
        </div> : reverseOnly && preview ? <Facts rows={[
          [t("期间", "Period"), statementPeriod(preview, data, t)],
          [t("第五年隐含营收", "Implied year-five revenue"), formatCurrency(preview.reverseValue, locale, preview.basis.currency)],
          [t("股权成本", "Cost of equity"), percent(preview.reverseInputs?.discountRate)],
          [t("股数变化", "Share change"), percent(preview.reverseInputs?.shareCagr)],
        ]} /> : state.view === "error" ? (
          reason ? <div id="valuation-draft-block"><Empty title={blockedMessage} /></div> : <QueryError error={query.error} retry={query.refetch} />
        ) : <Pending />}
        {reverseOnly && enabled && block && <p id="valuation-draft-block" className={draftStatusClass}>{blockedMessage}</p>}
      </Panel>
      {editor && <div className="mx-model-reference-grid grid grid-cols-1 gap-[20px] [&>:only-child]:col-span-full
        [@container_research-reading_(min-width:921px)]:[.mx-model-workbench[data-draft-enabled]_&]:col-span-full
        [@container_research-reading_(min-width:921px)]:[.mx-model-workbench[data-draft-enabled]_&]:grid-cols-2" ref={setReference} inert={switching} />}
      {!preview && state.view === "error" && <ModelAlternatives data={data} financial={family === "residual-income"} />}
    </div>
    {editor && !switching && <ModelDetails key={editorIdentity(editor)} result={currentReading?.result ?? editor} />}
  </ResearchReading>;
}

function ModelEditor({
  draftAction, draftModule, defaultBlock, publication, evidenceAction,
  output,
  referencePanel,
  methodology,
  initial,
  onReading,
  requestedFamily,
  currentBasis,
  recovered,
  reloadBasis,
  onDirty,
  data,
  revision,
  refreshing,
  onRetry,
}: {
  publication?: string | null;
  draftAction: HTMLSpanElement | null;
  draftModule: DraftModule | null;
  defaultBlock: string | null;
  /** The header slot for comparing the saved version this editor opened with new evidence. */
  evidenceAction: HTMLSpanElement | null;
  output: HTMLDivElement | null;
  referencePanel: HTMLDivElement | null;
  methodology?: string;
  initial: Preview;
  onReading: (reading: ModelReading) => void;
  requestedFamily?: Preview["basis"]["family"];
  currentBasis: string | null;
  recovered?: ManualChanges;
  reloadBasis: (changes: ManualChanges) => Promise<void>;
  onDirty: (dirty: boolean) => void;
  data: ResearchLensSnapshot;
  revision?: string | null;
  /** The default preview is being refetched, as after a broker refresh. */
  refreshing: boolean;
  /** Offered when that refetch failed; the last preview stays meanwhile. */
  onRetry?: () => void;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const client = useQueryClient();
  const { params, update } = useRouteState("push");
  const { update: replaceRoute } = useRouteState();
  const horizon = params.has("horizon")
    ? params.get("horizon") === "10"
      ? 10
      : 5
    : initial.horizon;
  const [inputs, setInputs] = useState<Scenarios>(() => initialValues(initial, recovered).inputs);
  // Locked assumptions stay as saved until the reader unlocks them; MaxAI never proposes them.
  const openedLocks = initial.savedModel?.lockedInputs ?? [];
  const [locked, setLocked] = useState<LockedInput[]>(() => sortedLocks(openedLocks));
  const lockKey = JSON.stringify(sortedLocks(locked));
  const isLocked = (scenario: string, key: keyof ScenarioInput) =>
    locked.some((lock) => lock.scenario === scenario && inputKey[lock.field] === key);
  // A version saved here becomes the one new evidence is compared with, without reloading the editor.
  const [savedHere, setSavedHere] = useState<NonNullable<Preview["savedModel"]>>();
  const savedModel = savedHere ?? initial.savedModel;
  // A link to a saved version's new evidence opens the review once, without a history entry.
  const [reviewOpen, setReviewOpen] = useState(() => Boolean(initial.savedModel) && params.get("evidence") === "open");
  const focusReview = useRef(reviewOpen);
  useEffect(() => {
    if (params.get("evidence")) replaceRoute({ evidence: null });
  }, [params, replaceRoute]);
  const evidenceToggle = useRef<HTMLButtonElement>(null);
  // A notice belongs to the version the editor opened from; opening its evidence settles it.
  const notice = useEvidenceNotice(initial.basis.ticker);
  const unopened = notice && savedModel && notice.modelId === savedModel.id ? notice : undefined;
  const settle = useEvidenceSeen();
  const settled = useRef("");
  // The review loads on first use, so it adds nothing to the research page's first paint.
  const [evidence, setEvidence] = useState<EvidenceModule | null>(null);
  const loadEvidence = () => {
    if (!evidence) void import("./valuation-maintenance").then((module) => setEvidence(() => module));
  };
  useEffect(() => {
    if (reviewOpen && !evidence) void import("./valuation-maintenance").then((module) => setEvidence(() => module));
  }, [reviewOpen, evidence]);
  const actions = useRef<DraftActions>(null);
  const [drafting, setDrafting] = useState(emptyReview);
  const { draft } = drafting;
  const cancelDraftLabel = t("取消起草", "Cancel draft");
  const discardDraftLabel = t("放弃草稿", "Discard draft");
  const [editingProposal, setEditingProposal] = useState<string | null>(null);
  const focusField = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (!focusField.current) return;
    const replacement = document.getElementById("assumption-" + focusField.current);
    if (replacement) {
      replacement.focus();
      focusField.current = null;
    }
  });
  const residual = initial.basis.family === "residual-income";
  const earnings = initial.basis.family === "net-income";
  const marginLabel = earnings || residual ? t("净利率", "Net margin") : t("现金流率","FCF margin");
  const [selected, setSelected] = useState<string>("base");
  const [activeField, setActiveField] =
    useState<keyof ScenarioInput>(residual ? "initialRoe" : "revenueCagr");
  const fields: {
    key: keyof ScenarioInput;
    label: string;
    min: number;
    max: number;
    scale: number;
    suffix: string;
  }[] = residual ? [
    {key:"initialRoe",label:t("第一年 ROE","Year-one ROE"),min:-80,max:200,scale:100,suffix:"%"},
    {key:"payout",label:t("派息率","Payout ratio"),min:0,max:100,scale:100,suffix:"%"},
    {key:"discountRate",label:t("股权资本成本","Cost of equity"),min:1,max:60,scale:100,suffix:"%"},
    {key:"terminalPb",label:t("终值市净率","Terminal P/B"),min:0,max:15,scale:1,suffix:"×"},
  ] : [
    {
      key: "revenueCagr",
      label: t("前五年营收增长", "Revenue growth · years 1–5"),
      min: -80,
      max: 200,
      scale: 100,
      suffix: "%",
    },
    {
      key: "targetFcfMargin",
      label: earnings ? t("目标净利率","Target net margin") : t("目标现金流率", "Target FCF margin"),
      min: -100,
      max: 100,
      scale: 100,
      suffix: "%",
    },
    {
      key: "discountRate",
      label: t("股权资本成本", "Cost of equity"),
      min: 1,
      max: 60,
      scale: 100,
      suffix: "%",
    },
    {
      key: "exitFcfMultiple",
      label: earnings ? t("终值市盈率","Terminal P/E") : t("终值现金流倍数", "Terminal FCF multiple"),
      min: 0,
      max: 100,
      scale: 1,
      suffix: "×",
    },
    {
      key: "shareCagr",
      label: t("每年股数变化", "Annual share-count change"),
      min: -30,
      max: 100,
      scale: 100,
      suffix: "%",
    },
  ];
  if (!residual && initial.formulaVersion !== "equity-proxy-projection-v1")
    fields.push({
      key: "rampYears",
      label: t("达到目标的年数", "Years to target margin"),
      min: 1,
      max: 10,
      scale: 1,
      suffix: "",
    });
  const [saveOpen, setSaveOpen] = useState(false);
  const saveTrigger = useRef<HTMLElement>(null);
  const [draftValue, setDraftValue] = useState<number | string | null>(null);
  const [validateInput, setValidateInput] = useState(false);
  const activeRange = fields.find(field => field.key === activeField);
  const invalidInput = draftValue !== null && activeRange !== undefined && assumptionValue(draftValue, activeRange) === null;
  const showInputError = invalidInput && validateInput;
  const clearInput = () => {
    setDraftValue(null);
    setValidateInput(false);
  };
  const [reason, setReason] = useState("");
  const [references, setReferences] = useState<
    NonNullable<Preview["references"]>
  >(() => initialValues(initial, recovered).references);
  const reference = useQuery({
    ...researchLensQuery(initial.basis.ticker, "analyst", revision ?? data.runId),
  });
  const analyst = object(reference.data?.analyst);
  const estimate = objects(analyst.revenueEstimate).find(
    (r) => str(r.period ?? r.index) === params.get("estimateRef"),
  );
  const estimateGrowth = numeric(estimate?.growth);
  const liveRequest = useMemo(
    () => ({
      family: initial.basis.family,
      formulaVersion: initial.formulaVersion,
      scenarios: inputs,
      horizon,
      dataVersion: initial.basis.dataVersion,
      references,
    }),
    [inputs, horizon, initial.basis.dataVersion, initial.basis.family, initial.formulaVersion, references],
  );
  const [debounced] = useDebouncedValue(liveRequest, 250);
  const liveFingerprint = JSON.stringify(liveRequest);
  const request = JSON.stringify(debounced);
  const query = useQuery({
    ...valuationPreviewQuery(initial, debounced),
    initialData: request === JSON.stringify(previewRequest(initial)) ? initial : undefined,
    placeholderData: keepPreviousData,
    enabled: !invalidInput,
  });
  const baseline = useQuery({
    ...valuationPreviewQuery(initial, previewRequest(initial, horizon)),
    enabled: horizon !== initial.horizon,
  });
  const initialAtHorizon =
    horizon === initial.horizon ? initial : baseline.data;
  const settledResult = useRetainedResult(!invalidInput ? query.data : undefined, Object.is);
  const result = settledResult ?? initial;
  const calculating = !invalidInput && (refreshing || query.isFetching || request !== liveFingerprint);
  const busy = invalidInput || calculating;
  const familySelection = requestedFamily ? "override" : initial.familySelection ?? "automatic";
  const [savedVersion, setSavedVersion] = useState<{fingerprint:string; selection:string; locks:string}>();
  const saved = !invalidInput && savedVersion?.fingerprint === liveFingerprint && savedVersion.selection === familySelection &&
    savedVersion.locks === lockKey;
  const dirty = Boolean(draft) || saveOpen || invalidInput || !saved && (
    draftValue !== null || liveFingerprint !== JSON.stringify(previewRequest(initial)) ||
    lockKey !== JSON.stringify(sortedLocks(openedLocks)));
  useBuildNavigationGuard(dirty);
  useLayoutEffect(() => {
    onDirty(dirty);
    return () => onDirty(false);
  }, [dirty, onDirty]);
  // The comparison follows the publication this page shows, so one reopened after a new
  // publication is made again.
  const reviewQuery = valuationMaintenanceQuery(initial, savedModel?.id, debounced, locked, publication,
    reviewOpen && !invalidInput);
  const review = useQuery(reviewQuery);
  // Only evidence a settled comparison shows is settled: never a placeholder kept from
  // earlier inputs, one being made again, nor evidence a newer notice names that it does not.
  const shown = reviewOpen && !review.isPlaceholderData && !review.isFetching
    ? shownEvidence(unopened, review.data) : undefined;
  const toggleReview = () => {
    loadEvidence();
    focusReview.current = !reviewOpen;
    // A notice can name evidence of a publication this page has not loaded yet. A comparison
    // made before it does not show that evidence, so opening it compares again.
    if (!reviewOpen && !invalidInput && !review.isPlaceholderData && predatesNotice(review.data, unopened)) {
      void client.resetQueries({ queryKey: reviewQuery.queryKey, exact: true });
    }
    setReviewOpen(!reviewOpen);
  };
  useEffect(() => {
    if (!shown) return;
    const key = shown.modelId + "\u0000" + shown.items.map((item) => item.key).join("\u0000");
    if (settled.current === key) return;
    settled.current = key;
    settle.mutate(shown);
  }, [shown, settle]);
  useLayoutEffect(() => {
    const section = document.getElementById("valuation-evidence");
    if (!reviewOpen || !focusReview.current || !section) return;
    focusReview.current = false;
    section.focus();
  }, [reviewOpen, evidence]);
  const save = useMutation({
    mutationFn: (payload: typeof liveRequest & { familySelection: string; reason: string; draftReview?: DraftReview;
      lockedInputs: LockedInput[] }) =>
      api(
        `/research/${encodeURIComponent(initial.basis.ticker)}/models`,
        jsonRequest("POST", payload),
      ),
    onSuccess: async (journal, payload) => {
      const version = (journal as { models?: { id: string; savedAt: string; preview: { id: string };
        lockedInputs?: LockedInput[] }[] }).models?.[0];
      if (version) setSavedHere({ id: version.id, savedAt: version.savedAt, previewId: version.preview.id,
        lockedInputs: version.lockedInputs ?? [] });
      setSavedVersion({
        selection:payload.familySelection,
        locks:JSON.stringify(payload.lockedInputs),
        fingerprint:JSON.stringify({
          family: payload.family,
          formulaVersion: payload.formulaVersion,
          scenarios: payload.scenarios,
          horizon: payload.horizon,
          dataVersion: payload.dataVersion,
          references: payload.references,
        }),
      });
      setSaveOpen(false);
      actions.current?.reset();
      if (payload.draftReview) await client.invalidateQueries({ queryKey: ["valuation-workbench", initial.basis.ticker] });
      await client.invalidateQueries({
        queryKey: ["workspace-valuation-assumptions"],
      });
      await client.invalidateQueries({
        queryKey: ["research-journal", initial.basis.ticker],
      });
      await client.invalidateQueries({ queryKey: evidenceNoticesQuery.queryKey });
    },
  });
  const failedBlock = drafting.error && draftBlockMessage(drafting.error, t) ? drafting.error : null;
  const draftBlock = defaultBlock ?? failedBlock ?? (query.error instanceof ApiError && query.error.status === 422
    ? query.error.message : reverseDraftBlock(result));
  const basisChanged = currentBasis !== initial.id;
  const staleDraft = drafting.stale || Boolean((draft || dirty) && currentBasis && basisChanged) ||
    Boolean(draft && (!currentBasis || [query.error, save.error].some(e => e instanceof ApiError && [409, 422].includes(e.status))));
  function unstageAccepted(): EditorValues {
    const manual = Object.fromEntries(keys.map(k => [k, { ...inputs[k] }]));
    let refs = references;
    if (draft) for (const p of draft.result.proposals) {
      if (draft.review.decisions[p.scenario][p.field] !== "accepted") continue;
      const key = inputKey[p.field];
      Object.assign(manual[p.scenario], { [key]: draft.before.scenarios[p.scenario].inputs[key] });
      if (key === "revenueCagr") refs = [...refs.filter(r => r.scenario !== p.scenario),
        ...(draft.before.references ?? []).filter(r => r.scenario === p.scenario)];
    }
    return { inputs: manual, references: refs };
  }
  function discardDraft() {
    const manual = unstageAccepted();
    setInputs(manual.inputs);
    setReferences(manual.references);
    clearInput();
    setEditingProposal(null);
    actions.current?.reset();
    save.reset();
  }
  // Keep the deterministic editor mounted when Settings withdraws consent.
  if (!draftModule && drafting !== emptyReview) {
    if (draft) {
      const manual = unstageAccepted();
      setInputs(manual.inputs);
      setReferences(manual.references);
      clearInput();
      setEditingProposal(null);
      setSaveOpen(false);
    }
    setDrafting(emptyReview);
  }
  function reloadForReview() {
    const manual = unstageAccepted();
    const fields = Object.fromEntries(keys.map(k => [k, Object.fromEntries(
      Object.entries(manual.inputs[k]).filter(([field, value]) =>
        value !== initial.scenarios[k].inputs[field as keyof ScenarioInput])
    )]));
    void reloadBasis({ fields, references: manual.references.filter(r => "revenueCagr" in fields[r.scenario]) });
  }
  const reReview = staleDraft && <div className={draftStatusClass} role="alert">
    {t("估值口径或父模型已改变。", "The valuation basis or parent model changed.")}{" "}
    <button type="button" className={textLinkClass} onClick={reloadForReview}>
      {t("重新载入并重审", "Reload for review")}
    </button>
  </div>;
  const changes = draft?.result.proposals.filter(p => p.value !== draft.before.scenarios[p.scenario].inputs[inputKey[p.field]]) ?? [];
  const accepted = changes.filter(p => draft?.review.decisions[p.scenario][p.field] === "accepted").length;
  const stagedScenarios = [...new Set(changes.filter(p =>
    draft?.review.decisions[p.scenario][p.field] !== "rejected").map(p => p.scenario))];
  const pendingScenarios = stagedScenarios.filter(key => {
    if (staleDraft || query.isError) return true;
    const settled = result.scenarios[key]?.inputs;
    const hasReview = changes.some(p => p.scenario === key && draft!.review.decisions[key][p.field] !== "unreviewed");
    return hasReview && (result.horizon !== horizon || !settled ||
      Object.entries(inputs[key]).some(([field, value]) => value !== settled[field as keyof ScenarioInput]) ||
      (invalidInput && selected === key));
  });
  const comparison = draft ? { ...result, scenarios: Object.fromEntries(
    Object.entries(result.scenarios).map(([key, row]) => {
      const started = changes.some(p => p.scenario === key && draft.review.decisions[key][p.field] !== "unreviewed");
      return [key, started ? row : {...row, ...draft.result.deskReadings[key]}];
    }),
  ) } : result;
  const scenarioNames: Record<string, string> = {
    bear: t("保守", "Bear"),
    base: t("中性", "Base"),
    bull: t("乐观", "Bull"),
  };
  const describe = (field: InputField, value: number | null | undefined) => {
    const spec = fields.find((item) => item.key === inputKey[field]);
    const label = spec?.label ?? field;
    if (value == null || !spec) return { label, text: "—" };
    return { label, text: number(value * spec.scale, spec.key === "rampYears" ? 0 : 2) + spec.suffix };
  };
  const toggleLock = (scenario: string, key: keyof ScenarioInput) => {
    setLocked((previous) => isLocked(scenario, key)
      ? previous.filter((lock) => !(lock.scenario === scenario && inputKey[lock.field] === key))
      : sortedLocks([...previous, { scenario: scenario as LockedInput["scenario"], field: fieldOf[key] }]));
  };
  const base = result.scenarios.base;


  const current = result.scenarios[selected] ?? base;
  const sourceLabel = assumptionSource(initial, t);
  const latestFact = (metric: string) =>
    data.financialFacts?.observations.find(
      (o) =>
        o.periodId === (result.basis.periodId ?? data.financialFacts?.latestTtm) && o.metric === metric,
    )?.value;
  const editedBase = JSON.stringify(base.inputs) !== JSON.stringify(initial.scenarios.base.inputs);
  const stale = Boolean(onRetry) || query.isError;
  useLayoutEffect(() => {
    onReading({ initial, result, edited: editedBase, source: sourceLabel, stale, busy: calculating });
  }, [initial, result, editedBase, sourceLabel, stale, calculating, onReading]);
  return (
    <>
      {draftModule && <draftModule.DraftController initial={initial} requestedFamily={requestedFamily} horizon={horizon}
        inputs={inputs} locked={locked} publication={publication} currentBasis={currentBasis} actions={actions}
        onChange={setDrafting} />}
      {evidenceAction && savedModel && createPortal(<>
        <Button ref={evidenceToggle} variant="secondary"
          aria-expanded={reviewOpen} aria-controls="valuation-evidence"
          aria-describedby={unopened ? "valuation-evidence-notice" : undefined}
          onPointerEnter={loadEvidence} onFocus={loadEvidence}
          onClick={toggleReview}>
          {t("看新证据", "See new evidence")}
          {unopened && <span className={evidenceDotClass + " ms-mx-xs"} aria-hidden="true" />}
        </Button>
        {unopened && <span id="valuation-evidence-notice" className="sr-only">
          {t("有新证据：", "New evidence: ") + noticeKinds(unopened, t)}
        </span>}
      </>, evidenceAction)}
      {draftAction && createPortal(<>
        {/* Reserve both translated captions before either can appear. */}
        <span className="mx-valuation-draft-reservation invisible hidden
          [@container_research-reading_(min-width:921px)]:grid [@container_research-reading_(min-width:921px)]:[&>*]:[grid-area:1/1]" aria-hidden="true">
          {[cancelDraftLabel, discardDraftLabel].map(label => (
            <span key={label} className={buttonVariants({ variant: "secondary" })}>{label}</span>
          ))}
        </span>
        {draft ? <Button variant="secondary" onClick={discardDraft}>
          {discardDraftLabel}
        </Button> : <Button variant="secondary"
          aria-describedby={draftBlock ? "valuation-draft-block" : undefined}
          disabled={!drafting.phase && (busy || stale || staleDraft || basisChanged || Boolean(draftBlock))}
          onClick={() => { if (drafting.phase) actions.current?.cancel(); else { setEditingProposal(null); void actions.current?.start(result); } }}>
          {drafting.phase ? cancelDraftLabel : t("✦ 起草", "✦ Draft")}
        </Button>}
      </>, draftAction)}
      {draftModule && draftBlock && <p className={draftStatusClass} id="valuation-draft-block">{draftBlockMessage(draftBlock, t, "complete-ttm-currency-and-share-count-required")}</p>}
      {output && createPortal(
          <Panel
            title={t("情景估值", "Scenario valuation")}
            id="valuation-results" className="scroll-mt-[20px] [@container_research-reading_(max-width:920px)]:scroll-mt-[56px]"
            action={
              <div className="flex flex-wrap items-center gap-mx-xs">
                <a
                  href="#valuation-assumptions"
                  data-slot="button"
                  className={cn(buttonVariants({ variant: "ghost" }), "mx-model-jump hidden [@media(max-width:1100px)]:inline-flex px-1 text-xs")}
                >
                  {t("调整假设", "Adjust assumptions")}
                </a>
                <Segments
                  label={t("预测年限", "Horizon")}
                  value={String(horizon)}
                  onChange={(v) => update({ horizon: v })}
                  options={[
                    { value: "5", label: t("5 年", "5 years") },
                    { value: "10", label: t("10 年", "10 years") },
                  ]}
                />
                <span className="mx-preview-status min-w-[6.5em] min-h-[1lh] text-[12px] text-muted-foreground">
                  <span role="status">{calculating ? t("计算中…", "Calculating…") : ""}</span>
                  {invalidInput && <span className={showInputError ? undefined : "invisible"}>
                    {t("请完成输入", "Complete the input")}
                  </span>}
                </span>
              </div>
            }
          >
            <ValuationScenarioComparison
              preview={comparison}
              beforeDraft={draft?.before}
              stagedScenarios={stagedScenarios}
              pendingScenarios={pendingScenarios}
              selected={selected}
              onSelect={(key) => {
                setSelected(key);
                clearInput();
              }}
            />
            {onRetry && !refreshing && (
              <div className="mx-model-refresh m-0 mt-[12px] flex flex-wrap items-center gap-[8px]" role="alert">
                <Tag tone="warn">{t("未能按最新价格重算", "Not revalued at the latest price")}</Tag>
                <Button
                  variant="ghost"
                  onClick={onRetry}
                >
                  <RotateCw size={16} aria-hidden="true" />
                  {t("重试", "Retry")}
                </Button>
              </div>
            )}
            {reviewOpen && savedModel && (evidence ? <evidence.EvidenceReview review={review.data} error={review.error}
              pending={review.isFetching} retry={() => void review.refetch()} selected={selected}
              currency={result.basis.currency} describe={describe}
              close={() => { setReviewOpen(false); evidenceToggle.current?.focus(); }} />
              : <Pending compact height={196} />)}
            {!reviewOpen && initialAtHorizon &&
              !busy &&
              !query.isError &&
              inputs[selected] &&
              JSON.stringify(inputs[selected]) !== JSON.stringify(initial.scenarios[selected].inputs) && (
                <div className="mx-model-change m-0 mt-mx-md flex justify-between gap-mx-md border-t border-border pt-[12px]
                  text-[12px] [&_strong]:tabular-nums [@media(max-width:700px)]:flex-wrap" role="status">
                  <span>
                    {scenarioNames[selected]} · {t("相对初始假设", "vs initial assumptions")}
                  </span>
                  <strong>
                    {quoteValue(
                      current.value - initialAtHorizon.scenarios[selected].value,
                      result.basis.currency,
                    )}{" "}
                    / {t("股", "share")}
                  </strong>
                </div>
              )}
            {query.isError && (
              <p role="alert">
                {t("预览计算失败，当前仍为上次结果。", "Preview failed. The previous result is retained.")}
              </p>
            )}
            <Disclosure className="mx-disclosure mx-valuation-disclosure rounded-(--radius-heat-tile) [padding-block:5px]">
              <summary className={valuationSummaryClass}>{t("比较情景假设", "Compare scenario assumptions")}</summary>
              <Table containerProps={{ className: "mx-table-scroll" }} label={t("情景对比", "Scenario comparison")} className={financialTableClass}>
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">{t("情景", "Scenario")}</TableHead>
                    <TableHead scope="col">{residual ? "ROE" : t("增长", "Growth")}</TableHead>
                    <TableHead scope="col">{residual ? t("派息率", "Payout") : marginLabel}</TableHead>
                    <TableHead scope="col">{t("折现率", "Discount")}</TableHead>
                    <TableHead scope="col">{t("价值", "Value")}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {keys.map((k) => (
                    <TableRow key={k}>
                      <TableHead scope="row">{scenarioNames[k]}</TableHead>
                      <TableCell>
                        {percent(
                          residual
                            ? result.scenarios[k].inputs.initialRoe
                            : result.scenarios[k].inputs.revenueCagr,
                        )}
                      </TableCell>
                      <TableCell>
                        {percent(
                          residual
                            ? result.scenarios[k].inputs.payout
                            : result.scenarios[k].inputs.targetFcfMargin,
                        )}
                      </TableCell>
                      <TableCell>{percent(result.scenarios[k].inputs.discountRate)}</TableCell>
                      <TableCell>{quoteValue(result.scenarios[k].value, result.basis.currency)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Disclosure>
          </Panel>, output)}
          {draftModule && <draftModule.DraftStatus phase={drafting.phase} error={failedBlock ? null : drafting.error}
            cancelled={drafting.cancelled} summary={!draft ? null : changes.length ?
              t("{changes} 处改动 · 已接受 {accepted}", "{changes} proposed · {accepted} accepted").replace("{changes}", String(changes.length)).replace("{accepted}", String(accepted)) :
              t("此次起草保留了当前假设。", "The draft retains the current assumptions.")} />}
          {reReview}
          <Segments
            label={t("编辑情景", "Edit scenario")}
            value={selected}
            onChange={(v) => {
              setSelected(v);
              clearInput();
            }}
            options={keys.map((key) => ({
              value: key,
              label: scenarioNames[key],
            }))}
          />
          {!residual && params.get("estimateRef") && (
            <div className="mx-model-reference">
              <strong>{t("营收增长参考", "Revenue-growth reference")}</strong>
              <p>
                {forecastPeriodLabel(analyst, params.get("estimateRef"), t)} · {percent(estimateGrowth, true)}
              </p>
              <Button
                variant="secondary"
                disabled={estimateGrowth == null || estimateGrowth < -0.8 || estimateGrowth > 2 ||
                  isLocked(selected, "revenueCagr")}
                onClick={() => {
                  if (estimateGrowth == null) return;
                  const p = draft?.result.proposals.find(p => p.scenario === selected && p.field === "revenue_cagr");
                  if (p) actions.current?.decide(p, "edited");
                  setInputs((v) => ({
                    ...v,
                    [selected]: { ...v[selected], revenueCagr: estimateGrowth },
                  }));
                  setReferences((v) => [
                    ...v.filter((r) => r.scenario !== selected),
                    {
                      metric: "revenueGrowth",
                      scenario: selected as "bear" | "base" | "bull",
                      period: str(estimate?.endDate || params.get("estimateRef")),
                      asOf: str(estimate?.asOf || analyst.asOf),
                      value: estimateGrowth,
                      source: "yahoo-finance-consensus",
                      adjustment: 0,
                    },
                  ]);
                  setActiveField("revenueCagr");
                  clearInput();
                  update({ estimateRef: null });
                }}
              >
                {t("设为当前情景的前五年增长", "Apply to years 1–5 of this scenario")}
              </Button>
            </div>
          )}
          <div
            className="mx-assumption-picker mt-[18px] grid grid-cols-1 gap-[4px]
              [@media(max-width:1100px)_and_(width>700px)]:grid-cols-2
              data-reviewing:[block-size:26rem] data-reviewing:overflow-y-auto data-reviewing:[align-content:start] data-reviewing:[scrollbar-gutter:stable]"
            data-reviewing={Boolean(drafting.phase || draft) || undefined}
            role="group"
            aria-label={t("选择要调整的假设", "Choose an assumption to adjust")}
          >
            {fields.map((field) => {
              const p = draft?.result.proposals.find(p => p.scenario === selected && inputKey[p.field] === field.key);
              const decision = p && draft?.review.decisions[selected][p.field];
              const old = draft?.before.scenarios[selected].inputs[field.key];
              if (draftModule && draft && p && p.value !== old && decision !== "rejected" && decision !== "edited" &&
                editingProposal !== selected + field.key) {
                return <draftModule.ProposalRow key={field.key} draft={draft} proposal={p} label={field.label} scale={field.scale} suffix={field.suffix} disabled={staleDraft}
                  edit={() => { focusField.current = field.key; setActiveField(field.key); setEditingProposal(selected + field.key); clearInput(); }}
                  decide={next => {
                    if (next === "rejected") focusField.current = field.key;
                    actions.current?.decide(p, next);
                    clearInput();
                    setInputs(prev => ({ ...prev, [selected]: { ...prev[selected], [field.key]: next === "accepted" ? p.value : old } }));
                    if (field.key === "revenueCagr") {
                      setReferences(refs => [
                        ...refs.filter(r => r.scenario !== selected),
                        ...(next === "rejected" ? (draft.before.references ?? []).filter(r => r.scenario === selected) : []),
                      ]);
                    }
                  }} />;
              }
              const fieldLocked = isLocked(selected, field.key);
              const lockMark = fieldLocked && <><Lock className="mx-lock-mark ms-[4px] inline text-muted-foreground align-[-1px]" size={16} aria-hidden="true" />
                <span className="sr-only">{t("已锁定", "Locked")}</span></>;
              return field.key === activeField ? (
                // The selected row is the input; its label names the field once.
                <div key={field.key} className="mx-assumption-edit flex flex-wrap items-center justify-between gap-x-mx-xs gap-y-[4px]
                    rounded-(--radius-heat-tile) border border-border bg-muted py-[5px] pr-[5px] pl-mx-sm text-[12px]" data-locked={fieldLocked || undefined}>
                  <label className="[min-inline-size:0] me-auto wrap-anywhere" id={"assumption-label-" + field.key} htmlFor={"assumption-" + field.key}>{field.label}</label>
                  <NumericInput
                    id={"assumption-" + field.key}
                    className="[min-inline-size:0] flex-[0_0_7rem] text-end font-semibold tabular-nums [.mx-assumption-edit[data-locked]_&]:text-muted-foreground"
                    key={selected + field.key}
                    required={!fieldLocked}
                    readOnly={fieldLocked}
                    aria-invalid={showInputError}
                    aria-describedby={showInputError ? "assumption-error" : undefined}
                    value={draftValue ?? Number(((inputs[selected][field.key] ?? 0) * field.scale).toFixed(3))}
                    onChange={(raw) => {
                      if (fieldLocked) return;
                      setDraftValue(raw);
                      const value = assumptionValue(raw, field);
                      if (value === null) return;
                      setValidateInput(false);
                      if (p) actions.current?.decide(p, "edited");
                      setInputs((previous) => ({
                        ...previous,
                        [selected]: { ...previous[selected], [field.key]: value / field.scale },
                      }));
                      if (field.key === "revenueCagr")
                        setReferences((v) => v.filter((r) => r.scenario !== selected));
                    }}
                    onBlur={() => { if (invalidInput) setValidateInput(true); }}
                    clampOnBlur={false}
                    min={field.min}
                    max={field.max}
                    step={field.key === "rampYears" || field.key === "exitFcfMultiple" ? 1 : 0.5}
                    decimalScale={field.key === "rampYears" ? 0 : 2}
                    suffix={field.suffix}
                  />
                  <Button variant="ghost" size="icon" className="text-muted-foreground aria-pressed:text-link"
                    aria-pressed={fieldLocked}
                    aria-label={t("锁定", "Lock")} aria-describedby={"assumption-label-" + field.key}
                    disabled={invalidInput}
                    onClick={() => toggleLock(selected, field.key)}>
                    {fieldLocked ? <Lock size={16} aria-hidden="true" /> : <LockOpen size={16} aria-hidden="true" />}
                  </Button>
                  <div className="mx-assumption-feedback basis-full empty:absolute empty:[inline-size:1px] empty:[block-size:1px] empty:overflow-hidden" aria-live="polite">
                    {/* Reserve the wrapped feedback while editing so blur cannot move a pointer target. */}
                    {invalidInput && <FieldError
                      key={showInputError ? "error" : "space"}
                      id={showInputError ? "assumption-error" : undefined}
                      className={showInputError ? undefined : "invisible"}
                    >
                      <CircleAlert className="size-4 shrink-0" aria-hidden="true" />
                      {t("请输入", "Enter a value between ") + field.min + " – " + field.max + field.suffix}
                    </FieldError>}
                  </div>
                </div>
              ) : (
                <Button
                  key={field.key}
                  id={"assumption-" + field.key}
                  variant="ghost"
                  className="w-full justify-between whitespace-normal px-2.5 py-2 text-start text-xs font-normal"
                  onClick={() => {
                    focusField.current = field.key;
                    setActiveField(field.key);
                    clearInput();
                  }}
                >
                  <span className="min-w-0 wrap-anywhere">{field.label}</span>
                  <strong className="shrink-0 whitespace-nowrap tabular-nums">
                    {number((inputs[selected][field.key] ?? 0) * field.scale, 2)}
                    {field.suffix}
                    {lockMark}
                  </strong>
                </Button>
              );
            })}
          </div>
          <Disclosure className="mx-model-sources mx-valuation-disclosure m-0 my-[12px] text-[12px] [&_p]:leading-[1.7]
              phone-viewport:pointer-coarse:[margin-block:16px]" id="valuation-assumption-sources">
            <summary className={valuationSummaryClass}>{t("参数依据", "Assumption sources")}</summary>
            {draftModule && draft && <draftModule.DraftEvidence draft={draft} />}
            <Facts
              rows={fields.map((field) => {
                const ref = references.find((r) => r.scenario === selected);
                const changed = inputs[selected][field.key] !== initial.scenarios[selected].inputs[field.key];
                return [
                  field.label,
                  field.key === "revenueCagr" && ref
                    ? `${ref.source === "historical-revenue-cagr" ? t("历史营收 CAGR", "Historical revenue CAGR") : t("营收共识", "Revenue consensus")} · ${ref.period}`
                    : changed
                      ? t("本次调整", "Current edit")
                      : sourceLabel,
                ];
              })}
            />
          </Disclosure>
          <Button
            variant="ghost"
            onClick={() => {
              clearInput();
              actions.current?.reset();
              setEditingProposal(null);
              setInputs(Object.fromEntries(keys.map((k) => [k, initial.scenarios[k].inputs])));
              setReferences(initial.references ?? []);
              setLocked(sortedLocks(openedLocks));
            }}
          >
            {t("重置假设", "Reset assumptions")}
          </Button>
          <Button
            ref={saveTrigger}
            fullWidth
            onClick={() => {
              if (invalidInput) {
                flushSync(() => setValidateInput(true));
                document.getElementById("assumption-" + activeField)?.focus();
                return;
              }
              setSaveOpen(true);
            }}
            loading={save.isPending}
            loadingLabel={t("保存中…", "Saving…")}
            disabled={!invalidInput && (calculating || query.isError || saved || staleDraft || Boolean(drafting.phase))}
            focusableWhenDisabled={saved || undefined}
          >
            {saved ? t("已保存", "Saved") : t("保存模型版本", "Save model version")}
          </Button>
          {save.isError && !staleDraft && <p role="alert">{t("保存失败，请重试。", "Could not save. Try again.")}</p>}
      {referencePanel && createPortal(<>
        <Panel
          title={t("经营参考", "Operating reference")}
          action={
            <span className={researchUnitClass}>
              {statementPeriod(result, data, t)}
            </span>
          }
          help={methodology}
        >
          <div className={metricGridClass + " grid-cols-[1fr_1fr] not-phone-viewport:[&_.mx-number]:text-[26px]"}>
            {residual ? <Metric label={t("普通股净利润", "Common earnings")} value={quoteValue(result.basis.commonEarnings, result.basis.currency, { style: "compact", locale })} /> :
              <Metric label={t("营收", "Revenue")} value={quoteValue(result.basis.revenue, result.basis.currency, { style: "compact", locale })} />}
            <Metric
              label={residual ? t("每股净资产", "Book value per share") : marginLabel}
              value={
                residual
                  ? quoteValue(result.basis.bookPerShare, result.basis.currency)
                  : percent(result.basis.startMargin, false, 2)
              }
            />
          </div>
          <Disclosure variant="chart-data" className="mx-valuation-disclosure [&_.mx-facts>div]:py-[8px]">
            <summary className={valuationSummaryClass}>{t("基数与资本结构", "Basis & capital structure")}</summary>
            <Facts
              rows={[
                [
                  t("报表 → 报价", "Reporting → quote"),
                  `${result.basis.reportingCurrency ?? result.basis.currency} → ${result.basis.currency} · ${result.basis.fxRate ?? "—"}`,
                ],
                ...(result.basis.ordinaryPerReceipt
                  ? ([
                      [
                        t("每份存托凭证对应普通股", "Ordinary shares per receipt"),
                        String(result.basis.ordinaryPerReceipt),
                      ],
                    ] as [string, string][])
                  : []),
                [t("模型股数", "Model share count"), number(result.basis.shares, 0)],
                [
                  t("现金及短期投资", "Cash & short-term investments"),
                  compact(latestFact("cash"), locale) + " " + (data.financialFacts?.currency ?? ""),
                ],
                [
                  t("总债务", "Total debt"),
                  compact(latestFact("debt"), locale) + " " + (data.financialFacts?.currency ?? ""),
                ],
              ]}
            />
            <a
              className={textLinkClass}
              href={`/research?ticker=${encodeURIComponent(data.ticker)}&view=fundamentals&financialMode=cash&frequency=ttm`}
            >
              {t("查看现金流与披露", "View cash flow & disclosures")} ↗
            </a>
          </Disclosure>
        </Panel>
        {!residual && <GrowthContext data={data} analyst={analyst} />}
      </>, referencePanel)}
      <WorkspaceDialog
        open={saveOpen}
        onClose={() => setSaveOpen(false)}
        title={t("保存模型版本", "Save model version")}
        finalFocus={() => saveTrigger.current}
      >
        <Facts
          rows={[
            [t("预测年限", "Horizon"), `${horizon}Y`],
            [scenarioNames[selected], quoteValue(current.value, result.basis.currency)],
          ]}
        />
        <TextareaField
          name="reason"
          label={t("记录这次判断的理由", "Reason for this view")}
          placeholder={t(
            "例如：增长回归历史均值，现金流率保持稳定。",
            "For example: growth returns to its historical average while the cash-flow margin holds.",
          )}
          value={reason}
          onChange={(e) => setReason(e.currentTarget.value)}
          rows={2}
          maxLength={4000}
        />
        <div className="mt-mx-md flex flex-wrap items-center justify-end gap-mx-md">
          <Button variant="secondary" onClick={() => setSaveOpen(false)}>
            {t("取消", "Cancel")}
          </Button>
          <Button
            onClick={() => save.mutate({ ...liveRequest, familySelection, reason, draftReview: draft?.review,
              lockedInputs: sortedLocks(locked) })}
            loading={save.isPending}
            loadingLabel={t("保存中…", "Saving…")}
            disabled={busy || query.isError || staleDraft || Boolean(drafting.phase)}
          >
            {t("保存版本", "Save version")}
          </Button>
        </div>
        {reReview}
        {save.isError && !staleDraft && <p role="alert">{t("保存失败，请重试。", "Could not save. Try again.")}</p>}
      </WorkspaceDialog>
    </>
  );
}

function ModelDetails({ result }: { result: Preview }) {
  const t = useCopy();
  const [worksheet, setWorksheet] = useState("base");
  return <>
    <div id="research-sensitivity"><ValuationSensitivity result={result} /></div>
    <div id="research-worksheet"><ValuationWorksheet result={result}
      projection={result.scenarios[worksheet] ?? result.scenarios.base}
      worksheet={worksheet} onWorksheet={setWorksheet}
      scenarioNames={{ bear: t("保守", "Bear"), base: t("中性", "Base"), bull: t("乐观", "Bull") }} /></div>
  </>;
}
