"use client";

import { textLinkClass } from "@/ui/workspace-primitives";
import { Disclosure } from "@/components/ui/disclosure";
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { WorkspaceSheet } from "./overlay";
import { TextareaField, TextField } from "@/components/ui/form-field";
import { useBuildNavigationGuard } from "@/ui/publication-provider";
import { evidenceDotClass, financialTableClass } from "./research-styles";
import type { components } from "@/lib/api-schema";
import type { ResearchLensSnapshot } from "@/lib/types";
import { skipToken, useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { ArrowUpRight } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { quoteUnit, quoteValue } from "./financial-values";
import {
  clearNoteDraft,
  emptyNoteDraft,
  isNoteDraftDirty,
  noteBaselineDraft,
  openNoteDraft,
  saveNoteDraft,
  toNoteInput,
  type NoteDraft,
} from "./research-note-draft";
import { useLocale } from "@/components/locale-provider";
import { formatDateTime } from "@/ui/formatters";
import { ApiError, api, compact, jsonRequest, number, percent, safeUrl } from "@/workspace/data";
import { ValuationFloorNote } from "./valuation-floor-note";
import { EvidenceTable } from "./evidence-table";
import {
  Empty,
  Panel,
  Pending,
  QueryError,
  QueryReadStatus,
  Segments,
  useCopy,
} from "./foundation";
import { ResearchDocuments } from "./research-evidence";
import { useRouteState } from "./route-state";
import { noticeKinds, useEvidenceNotice } from "./evidence-notices";
import Link from "./link";
import { SelectPicker } from "./picker";

const noteListClass = "mx-note-list grid [.mx-notes-bar+&]:mt-5 [&_article]:py-6 [&_article]:border-b [&_article]:border-border [&_article:first-child]:pt-0 [&_article:last-child]:border-b-0";
const noteCopyClass = "mx-preserve-lines leading-[1.7] wrap-anywhere whitespace-pre-wrap";

type Journal = components["schemas"]["ResearchJournal"];
type Note = components["schemas"]["ResearchNote"];
type NoteInput = components["schemas"]["ResearchNoteInput"];
type NoteEditor = { note?: Note; draft: NoteDraft };
const noteFields = ["title", "urls"] as const;
type NoteField = (typeof noteFields)[number] | "reviewDate";
type NoteError = "conflict" | "resolution" | "save";
type NoteErrors = ReadonlyMap<string | undefined, NoteError>;
type NoteChange =
  | { action: "save" | "archive"; id?: string; content: NoteInput }
  | { action: "keep"; id: string; content: NoteInput }
  | { action: "load"; id: string };

export function ResearchNotebook({ data, fund = false }: { data: ResearchLensSnapshot; fund?: boolean }) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const client = useQueryClient();
  const { params, update } = useRouteState("push");
  const section = fund ? "notes" : params.get("notebook") ?? "notes";
  const [archived, setArchived] = useState(false);
  const [editor, setEditor] = useState<NoteEditor | null>(null);
  useBuildNavigationGuard(Boolean(editor));
  const editorRef = useRef<NoteEditor | null>(null);
  const newNoteButton = useRef<HTMLButtonElement>(null);
  const returnFocusTo = useRef<HTMLElement | null>(null);
  const [history, setHistory] = useState<Note | null>(null);
  const historyTrigger = useRef<HTMLElement>(null);
  const [checked, setChecked] = useState<Partial<Record<NoteField, boolean>>>({});
  const [invalidReviewDate, setInvalidReviewDate] = useState<string | null>(null);
  const draft = editor?.draft ?? emptyNoteDraft();
  const dirty = Boolean(editor) && isNoteDraftDirty(draft, noteBaselineDraft(editor?.note));
  const showEditor = (next: NoteEditor | null) => {
    editorRef.current = next;
    setEditor(next);
  };
  const journalKey = ["research-journal", data.ticker];
  const journalPath = `/research/${encodeURIComponent(data.ticker)}/journal`;
  const mutationKey = ["research-note-change", data.ticker];
  const errorKey = ["research-note-errors", data.ticker];
  const { data: errors } = useQuery<NoteErrors>({ queryKey: errorKey, queryFn: skipToken, gcTime: Infinity });
  const editorError = editor && errors?.get(editor.note?.id);
  const createError = errors?.get(undefined);
  const conflict = editorError === "conflict" || editorError === "resolution";
  const noteErrorText = (error: NoteError) => {
    if (error === "conflict") return t("笔记已有更新。", "This note has changed.");
    if (error === "resolution") return t("无法处理冲突，请重试。", "Could not resolve the conflict. Try again.");
    return t("无法保存笔记。", "Could not save the note.");
  };
  const setNoteError = (id: string | undefined, error?: NoteError) => {
    client.setQueryData<NoteErrors>(errorKey, (previous) => {
      if (!error && !previous?.has(id)) return previous;
      const next = new Map(previous);
      if (error) next.set(id, error);
      else next.delete(id);
      return next;
    });
  };
  const query = useQuery({
    queryKey: journalKey,
    queryFn: ({ signal }) => api<Journal>(journalPath, { signal }),
    enabled: section === "notes" || section === "models",
    staleTime: 60_000,
  });
  const save = useMutation({
    mutationKey,
    mutationFn: async (change: NoteChange) => {
      const { action, id } = change;
      let content = "content" in change ? change.content : undefined;
      if (action === "load" || action === "keep") {
        const journal = await api<Journal>(journalPath);
        const note = journal.notes?.find((item) => item.id === id);
        const latest = note?.revisions.at(-1);
        if (!note || !latest) throw new Error("Research note is unavailable");
        if (action === "load") return note;
        content = { ...change.content, archived: latest.content.archived, expectedRevision: latest.revision };
      }
      await api<Journal>(
        id ? `${journalPath}/${encodeURIComponent(id)}` : journalPath,
        jsonRequest(id ? "PUT" : "POST", content),
      );
    },
    onSuccess: async (_note, { id, action }) => {
      if (action !== "archive") {
        clearNoteDraft(data.ticker, id);
        setNoteError(id);
      }
      // Refetch after each write so overlapping saves of different notes cannot
      // replace the journal with an older response.
      await client.invalidateQueries({ queryKey: journalKey });
    },
    onError: (error, { id, action }) => {
      if (action === "archive") return;
      const conflict = error instanceof ApiError &&
        error.status === 409 && error.message === "research-note-revision-conflict";
      setNoteError(id, conflict ? "conflict" : action === "save" ? "save" : "resolution");
    },
  });
  const pending = useMutationState({
    filters: { mutationKey, status: "pending" },
    select: ({ state }) => state.variables as NoteChange,
  });
  const editingAction = editor && pending.find(({ id }) => id === editor.note?.id)?.action;
  const readOnly = Boolean(editingAction);
  const noteBusy = (id?: string) => client.isMutating({
    mutationKey,
    predicate: ({ state }) => (state.variables as NoteChange).id === id,
  }) > 0;
  const changeNote = (change: NoteChange) => {
    if (!noteBusy(change.id)) save.mutate(change);
  };
  const applyEditorResult = useEffectEvent((change: NoteChange, note?: Note) => {
    const current = editorRef.current;
    if (!current || current.note?.id !== change.id || change.action === "archive") return;
    setChecked({});
    setInvalidReviewDate(null);
    showEditor(note ? { note, draft: noteBaselineDraft(note) } : null);
  });
  useEffect(() => client.getMutationCache().subscribe((event) => {
    if (event.type !== "updated" || event.action.type !== "success") return;
    const key = event.mutation.options.mutationKey;
    if (key?.[0] !== "research-note-change" || key[1] !== data.ticker) return;
    const change = event.mutation.state.variables as NoteChange;
    applyEditorResult(change, event.action.data as Note | undefined);
  }), [client, data.ticker]);
  const edit = (note?: Note, trigger?: HTMLElement | null) => {
    const draft = openNoteDraft(data.ticker, note);
    setChecked({});
    setInvalidReviewDate(null);
    returnFocusTo.current =
      trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    showEditor({ note, draft });
  };
  const updateDraft = (patch: Partial<NoteDraft>) => {
    const current = editorRef.current;
    if (!current || noteBusy(current.note?.id)) return;
    const id = current.note?.id;
    const draft = { ...current.draft, ...patch };
    saveNoteDraft(data.ticker, id, draft, noteBaselineDraft(current.note));
    showEditor({ ...current, draft });
  };
  const dismissEditor = () => showEditor(null);
  const discardEditor = () => {
    const current = editorRef.current;
    if (!current || noteBusy(current.note?.id)) return;
    clearNoteDraft(data.ticker, current.note?.id);
    setNoteError(current.note?.id);
    showEditor(null);
  };
  const fieldErrors = {
    title: draft.title.trim() ? undefined : t("请输入标题。", "Enter a title."),
    urls: (() => {
      const links = toNoteInput(draft).evidenceUrls ?? [];
      if (links.length > 20) return t("最多输入 20 条证据链接。", "Enter up to 20 evidence links.");
      if (links.some((link) => !safeUrl(link))) {
        return t("每行输入一个有效的 HTTP 或 HTTPS 链接。", "Enter one valid HTTP or HTTPS link per line.");
      }
    })(),
  };
  const validate = (form: HTMLFormElement) => {
    const date = form.elements.namedItem("reviewDate");
    const invalidDate = date instanceof HTMLInputElement && !date.validity.valid ? date : null;
    const first = noteFields.find((field) => fieldErrors[field]) ?? (invalidDate ? "reviewDate" : null);
    if (!first) return true;
    flushSync(() => {
      setChecked({ title: true, urls: true, reviewDate: true });
      setInvalidReviewDate(invalidDate?.value ?? null);
    });
    const target = form.elements.namedItem(first);
    if (target instanceof HTMLElement) target.focus();
    return false;
  };
  const resolveConflict = (action: "load" | "keep", form: HTMLFormElement | null) => {
    const current = editorRef.current;
    if (!current?.note) return;
    const id = current.note.id;
    if (action === "load") {
      changeNote({ action, id });
    } else if (form && validate(form)) {
      const reviewDate = new FormData(form).get("reviewDate");
      changeNote({ action, id, content: toNoteInput(current.draft, current.note, reviewDate) });
    }
  };
  const opened = Boolean(editor);
  const notes = (query.data?.notes ?? [])
    .filter((n) => Boolean(n.revisions.at(-1)?.content.archived) === archived)
    .reverse();
  return (
    <>
      {!fund && <Segments
        label={t("研究记录内容", "Research record contents")}
        value={section}
        onChange={(v) => update({ notebook: v })}
        options={[
          { value: "notes", label: t("研究笔记", "Notes") },
          { value: "models", label: t("模型版本", "Model versions") },
          { value: "filings", label: t("公司披露", "Disclosures") },
          { value: "news", label: t("新闻", "News") },
        ]}
      />}
      {(section === "notes" || section === "models") && <QueryReadStatus label={t("研究记录", "Research records")} failed={query.isError} ready={!!query.data && !query.isError} error={query.error} />}
      {section === "filings" || section === "news" ? (
        <ResearchDocuments data={data} news={section === "news"} />
      ) : query.isPending ? (
        <Pending />
      ) : query.isError ? (
        <QueryError retry={query.refetch} />
      ) : section === "models" ? (
        <ModelVersions journal={query.data} />
      ) : (
        <Panel>
          {/* The 研究笔记 segment names this list; the heading stays for assistive technology. */}
          <h2 className="sr-only">{t("研究笔记", "Research notes")}</h2>
          <div className="mx-notes-bar flex flex-wrap items-center justify-end gap-3 [&>p]:mr-auto [&>p]:text-muted-foreground">
            {!notes.length && (
              <p>
                {archived
                  ? t("没有归档笔记", "No archived notes")
                  : t("暂无笔记", "No notes yet")}
              </p>
            )}
            <div className="flex flex-wrap items-center gap-mx-xs">
              <Button variant="ghost" onClick={() => setArchived((v) => !v)}>
                {archived
                  ? t("返回笔记", "Active notes")
                  : t("已归档", "Archived")}
              </Button>
              <Button ref={newNoteButton} onClick={(e) => edit(undefined, e.currentTarget)}>
                {t("写笔记", "New note")}
              </Button>
            </div>
          </div>
          {notes.length > 0 && (
            <div className={noteListClass}>
              {notes.map((note) => {
                const revision = note.revisions.at(-1)!;
                const content = revision.content;
                const noteError = !editor && errors?.get(note.id);
                return (
                  <article key={note.id}>
                    <div className="mx-note-heading flex items-baseline justify-between gap-4 phone-viewport:flex-col phone-viewport:items-start phone-viewport:gap-2 [&_h3]:m-0 [&_time]:text-[12px] [&_time]:text-muted-foreground [&_time]:tabular-nums">
                      <h3 className="min-w-0 wrap-anywhere">{content.title}</h3>
                      <time dateTime={revision.savedAt}>{formatDateTime(revision.savedAt, locale, timeZone)}</time>
                    </div>
                    {content.thesis && (
                      <p className={noteCopyClass}>{content.thesis}</p>
                    )}
                    {content.invalidation && (
                      <div className="mx-note-invalidation my-5 border-l-2 border-border pl-4 [&_p]:my-2">
                        <strong>
                          {t("需要重新评估的条件", "Reconsider if")}
                        </strong>
                        <p className={noteCopyClass}>
                          {content.invalidation}
                        </p>
                      </div>
                    )}
                    {content.reviewDate && (
                      <p>
                        {t("复核日期", "Review date")} ·{" "}
                        <time>{content.reviewDate}</time>
                      </p>
                    )}
                    {content.modelId && !fund && (
                      <Button
                        type="button" variant="link" className="gap-1 px-0"
                        onClick={() =>
                          update({
                            notebook: "models",
                            model: content.modelId ?? null,
                          })
                        }
                      >
                        {t("关联模型", "Linked model")} <ArrowUpRight size={14} aria-hidden="true" />
                      </Button>
                    )}
                    {!!content.evidenceUrls?.length && (
                      <ul className="mx-note-links my-[1em] list-disc pl-[18px]">
                        {content.evidenceUrls.map((url, index) => {
                          const href = safeUrl(url);
                          return href && <li key={index}>
                            <a className="inline-flex items-center gap-1 wrap-anywhere" href={href} target="_blank" rel="noreferrer">
                              {new URL(href).hostname} <ArrowUpRight size={14} className="shrink-0" aria-hidden="true" />
                            </a>
                          </li>;
                        })}
                      </ul>
                    )}
                    <div className="flex flex-wrap items-center gap-mx-xs">
                      <Button
                        variant="ghost"
                        onClick={(e) => edit(note, e.currentTarget)}
                      >
                        {t("编辑", "Edit")}
                      </Button>
                      <Button
                        variant="ghost"
                        onClick={(event) => {
                          historyTrigger.current = event.currentTarget;
                          setHistory(note);
                        }}
                      >
                        {t("历史版本", "Revisions")} ({note.revisions.length})
                      </Button>
                      <Button
                        variant="ghost"
                        disabled={pending.some(({ id }) => id === note.id)}
                        onClick={() =>
                          changeNote({
                            action: "archive",
                            id: note.id,
                            content: {
                              ...content,
                              archived: !archived,
                              expectedRevision: revision.revision,
                            },
                          })
                        }
                      >
                        {archived ? t("恢复", "Restore") : t("归档", "Archive")}
                      </Button>
                    </div>
                    {noteError && <p role="alert">{noteErrorText(noteError)}</p>}
                  </article>
                );
              })}
            </div>
          )}
          {!editor && (createError || (save.isError && save.variables?.action === "archive")) && (
            <p role="alert">
              {createError ? noteErrorText(createError) : t(
                "保存失败，请刷新后重试。",
                "Save failed. Refresh and try again.",
              )}
            </p>
          )}
        </Panel>
      )}
      <WorkspaceSheet
        width={620}
        open={opened}
        onClose={dismissEditor}
        finalFocus={() => returnFocusTo.current?.isConnected ? returnFocusTo.current : newNoteButton.current}
        closeLabel={t("关闭笔记", "Close note")}
        className="mx-note-editor-sheet"
        title={
          editor?.note
            ? t("编辑笔记", "Edit note")
            : t("新笔记", "New note")
        }
      >
        <form
          className="mx-note-form grid gap-[18px]"
          noValidate
          onSubmit={(e) => {
            e.preventDefault();
            const current = editorRef.current;
            if (!current || conflict || !validate(e.currentTarget)) return;
            const reviewDate = new FormData(e.currentTarget).get("reviewDate");
            changeNote({
              action: "save",
              id: current.note?.id,
              content: toNoteInput(current.draft, current.note, reviewDate),
            });
          }}
        >
          <TextField
            data-autofocus
            label={t("标题", "Title")}
            name="title"
            required
            error={checked.title ? fieldErrors.title : undefined}
            onBlur={(event) => {
              if (event.relatedTarget instanceof HTMLButtonElement && event.relatedTarget.type === "submit") return;
              if (draft.title) setChecked((previous) => ({ ...previous, title: true }));
            }}
            readOnly={readOnly}
            maxLength={200}
            value={draft.title}
            onChange={(e) => updateDraft({ title: e.currentTarget.value })}
          />
          <TextareaField
            label={t("投资判断与依据", "Thesis & evidence")}
            name="thesis"
            minRows={7}
            readOnly={readOnly}
            maxRows={18}
            value={draft.thesis}
            onChange={(e) => updateDraft({ thesis: e.currentTarget.value })}
          />
          <TextareaField
            label={t("什么会改变这个判断", "What would change this thesis")}
            name="invalidation"
            minRows={3}
            readOnly={readOnly}
            value={draft.invalidation}
            onChange={(e) => updateDraft({ invalidation: e.currentTarget.value })}
          />
          <TextareaField
            label={t("证据链接 · 每行一个", "Evidence links · one per line")}
            name="urls"
            error={checked.urls ? fieldErrors.urls : undefined}
            onBlur={(event) => {
              if (event.relatedTarget instanceof HTMLButtonElement && event.relatedTarget.type === "submit") return;
              if (draft.urls) setChecked((previous) => ({ ...previous, urls: true }));
            }}
            rows={2}
            readOnly={readOnly}
            value={draft.urls}
            onChange={(e) => updateDraft({ urls: e.currentTarget.value })}
          />
          <SelectPicker
            clearable
            readOnly={readOnly}
            label={t("关联模型版本", "Related model version")}
            value={draft.modelId}
            onChange={(v) => updateDraft({ modelId: v })}
            options={(query.data?.models ?? []).map((m) => ({
              value: m.id,
              label: `${formatDateTime(m.savedAt, locale, timeZone)} · ${m.preview.horizon}Y · ${quoteValue(m.preview.scenarios.base.value, m.preview.basis.currency)}`,
            }))}
          />
          <TextField
            type="date"
            name="reviewDate"
            readOnly={readOnly}
            label={t("复核日期", "Review date")}
            value={invalidReviewDate ?? draft.reviewDate ?? ""}
            error={checked.reviewDate && invalidReviewDate !== null
              ? t("请输入完整有效的复核日期。", "Enter a complete and valid review date.") : undefined}
            onInput={({ currentTarget }) => {
              const { validity, value } = currentTarget;
              // Native date controls expose partial edits as an empty value.
              // Keep the last complete draft date until the entry is valid.
              setInvalidReviewDate(validity.valid ? null : value);
              if (validity.valid) updateDraft({ reviewDate: value || null });
            }}
          />
          {editorError && <p role="alert">{noteErrorText(editorError)}</p>}
          {conflict && (
            <div className="flex flex-wrap items-center gap-mx-xs">
              <Button
                type="button"
                variant="secondary"
                loading={editingAction === "load"}
                loadingLabel={t("载入中…", "Loading…")}
                disabled={readOnly}
                onClick={() => resolveConflict("load", null)}
              >
                {t("载入最新版本", "Load latest")}
              </Button>
              <Button
                type="button"
                loading={editingAction === "keep"}
                loadingLabel={t("保存中…", "Saving…")}
                disabled={readOnly}
                onClick={(event) => resolveConflict("keep", event.currentTarget.closest("form"))}
              >
                {t("用我的内容覆盖", "Keep my version")}
              </Button>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-mx-xs">
            <Button
              type="submit"
              className="flex-1"
              loading={editingAction === "save"}
              loadingLabel={t("保存中…", "Saving…")}
              disabled={readOnly || conflict}
            >
              {t("保存笔记", "Save note")}
            </Button>
            {dirty && (
              <Button
                type="button"
                variant="outline"
                disabled={readOnly}
                onClick={discardEditor}
              >
                {t("放弃草稿", "Discard draft")}
              </Button>
            )}
          </div>
        </form>
      </WorkspaceSheet>
      <WorkspaceSheet
        width={620}
        open={Boolean(history)}
        finalFocus={historyTrigger}
        onClose={() => setHistory(null)}
        title={t("笔记历史", "Note history")}
      >
        <div className={noteListClass}>
          {history?.revisions
            .toReversed()
            .map((r) => (
              <article key={r.revision}>
                <time dateTime={r.savedAt}>{formatDateTime(r.savedAt, locale, timeZone)}</time> · #{r.revision}
                <h3>{r.content.title}</h3>
                <p className={noteCopyClass}>{r.content.thesis}</p>
                {r.content.invalidation && (
                  <p className={noteCopyClass}>
                    {t("重新评估条件：", "Reconsider if: ")}
                    {r.content.invalidation}
                  </p>
                )}
              </article>
            ))}
        </div>
      </WorkspaceSheet>
    </>
  );
}

function ModelVersions({ journal }: { journal: Journal }) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const { params, update } = useRouteState("push");
  const models = journal.models ?? [];
  const notice = useEvidenceNotice(journal.ticker);
  const client = useQueryClient();
  const baseline = useMutation({
    mutationFn: (modelId: string | null) =>
      api<Journal>(
        `/research/${encodeURIComponent(journal.ticker)}/models/baseline`,
        jsonRequest("PUT", { modelId }),
      ),
    onSuccess: (updated) => {
      client.setQueryData(["research-journal", journal.ticker], updated);
      void client.invalidateQueries({ queryKey: ["dashboard-lens", "latest", "overview"] });
    },
  });
  const [compare, setCompare] = useState<string | null>(null);
  const [opened, setOpened] = useState<string | null>(null);
  const [scenario, setScenario] = useState("base");
  const detail = models.find((m) => m.id === opened);
  const selected =
    models.find((m) => m.id === params.get("model")) ?? models[0];
  const second =
    models.find((m) => m.id === compare) ??
    models.find((m) => m.id !== selected?.id);
  const columns = selected
    ? [selected, ...(second && second.id !== selected.id ? [second] : [])]
    : [];
  const options = models.map((m) => ({
    value: m.id,
    label: `${formatDateTime(m.savedAt, locale, timeZone)} · ${m.preview.horizon}Y`,
  }));
  return (
    <>
      <Panel
        title={t("已保存的模型", "Saved models")}
        action={
          models.length > 0 && (
            <div className="flex flex-wrap items-center gap-mx-md">
              <SelectPicker
                style={{ width: 180 }}
                aria-label={t("模型版本", "Model version")}
                value={selected.id}
                options={options}
                onChange={(v) => update({ model: v })}
              />
              <SelectPicker
                style={{ width: 180 }}
                aria-label={t("比较模型", "Compare model")}
                value={second?.id ?? null}
                options={options.filter((o) => o.value !== selected.id)}
                onChange={setCompare}
              />
            </div>
          )
        }
      >
        {!models.length ? (
          <Empty title={<Link className={textLinkClass} href={`/research?ticker=${encodeURIComponent(journal.ticker)}&view=valuation&valuationView=scenario`}>
            {t("在估值页保存一个模型版本", "Save a model version from Valuation")}
          </Link>} />
        ) : (
          <Table containerProps={{ className: "mx-table-scroll" }} label={t("冻结模型对比", "Saved model comparison")} className={financialTableClass}>
            <TableHeader>
              <TableRow>
                <TableHead scope="col">{t("模型内容", "Model detail")}</TableHead>
                {columns.map((m) => (
                  <TableHead scope="col" key={m.id}>
                    <time dateTime={m.savedAt}>{formatDateTime(m.savedAt, locale, timeZone)}</time>
                    <Button
                      className="flex"
                      variant="ghost"
                      size="table"
                      disabled={baseline.isPending}
                      aria-pressed={m.id === journal.baselineModelId}
                      onClick={() => baseline.mutate(m.id === journal.baselineModelId ? null : m.id)}
                    >
                      {m.id === journal.baselineModelId
                        ? t("取消基准", "Clear baseline")
                        : t("设为基准", "Set as baseline")}
                    </Button>
                    <Button className="flex" variant="ghost" size="table" onClick={() => setOpened(m.id)}>
                      {t("查看底稿", "Open worksheet")}
                    </Button>
                    {notice?.modelId === m.id && <>
                      <Link
                        href={`/research?ticker=${encodeURIComponent(journal.ticker)}&view=valuation&valuationView=scenario&evidence=open`}
                        data-slot="button"
                        className={cn(buttonVariants({ variant: "ghost", size: "table" }), "flex w-fit")}
                        aria-describedby="model-evidence-notice"
                      >
                        {t("看新证据", "See new evidence")}
                        <span className={evidenceDotClass + " ms-mx-xs"} aria-hidden="true" />
                      </Link>
                      <span id="model-evidence-notice" className="sr-only">
                        {t("有新证据：", "New evidence: ") + noticeKinds(notice, t)}
                      </span>
                    </>}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow>
                <TableHead scope="row">{t("模型", "Model")}</TableHead>
                {columns.map((m) => (
                  <TableCell key={m.id}>
                    {m.preview.basis.family === "residual-income"
                      ? t("剩余收益", "Residual income")
                      : m.preview.basis.family === "net-income"
                        ? t("净利润", "Net income")
                        : t("股权现金流", "Equity cash flow")}
                  </TableCell>
                ))}
              </TableRow>
              <TableRow>
                <TableHead scope="row">{t("预测年限", "Horizon")}</TableHead>
                {columns.map((m) => (
                  <TableCell key={m.id}>{m.preview.horizon}</TableCell>
                ))}
              </TableRow>
              <TableRow>
                <TableHead scope="row">{t("保存时现价", "Price at save")}</TableHead>
                {columns.map((m) => (
                  <TableCell key={m.id}>{quoteValue(m.preview.basis.spot, m.preview.basis.currency)}</TableCell>
                ))}
              </TableRow>
              {(["revenue", "shares", "startMargin"] as const).map((k, i) => (
                <TableRow key={k}>
                  <TableHead scope="row">
                    {
                      [
                        t("起始营收", "Starting revenue"),
                        t("起始股数", "Starting shares"),
                        t("起始利润率", "Starting margin"),
                      ][i]
                    }
                  </TableHead>
                  {columns.map((m) => (
                    <TableCell key={m.id}>
                      {k === "startMargin"
                        ? percent(m.preview.basis[k])
                        : (k === "revenue"
                          ? quoteValue(m.preview.basis.revenue, m.preview.basis.currency, { style: "compact", locale }) +
                            " " + quoteUnit(m.preview.basis.currency).currency
                          : compact(m.preview.basis[k], locale))}
                    </TableCell>
                  ))}
                </TableRow>
              ))}
              {(["bear", "base", "bull"] as const).map((k, i) => (
                <TableRow key={k}>
                  <TableHead scope="row">
                    {[t("保守估值", "Bear value"), t("中性估值", "Base value"), t("乐观估值", "Bull value")][i]}
                  </TableHead>
                  {columns.map((m) => (
                    <TableCell key={m.id}>
                      {quoteValue(m.preview.scenarios[k].value, m.preview.basis.currency)}
                      <ValuationFloorNote adjustment={m.preview.scenarios[k].equityFloorAdjustment} />
                    </TableCell>
                  ))}
                </TableRow>
              ))}
              {(
                [
                  "revenueCagr",
                  "targetFcfMargin",
                  "discountRate",
                  "shareCagr",
                  "exitFcfMultiple",
                  "rampYears",
                  "initialRoe",
                  "payout",
                  "terminalPb",
                ] as const
              ).map((k, i) => (
                <TableRow key={k}>
                  <TableHead scope="row">
                    {
                      [
                        t("营收增长", "Revenue growth"),
                        t("目标利润率", "Target margin"),
                        t("股权资本成本", "Cost of equity"),
                        t("股数增长", "Share growth"),
                        t("终值倍数", "Exit multiple"),
                        t("达到目标的年数", "Years to target margin"),
                        t("第一年 ROE", "Year-one ROE"),
                        t("派息率", "Payout"),
                        t("终值市净率", "Terminal P/B"),
                      ][i]
                    }{" "}
                    · {t("中性", "Base")}
                  </TableHead>
                  {columns.map((m) => (
                    <TableCell key={m.id}>
                      {(m.preview.basis.family === "residual-income" &&
                        !["discountRate", "initialRoe", "payout", "terminalPb"].includes(k)) ||
                      m.preview.scenarios.base.inputs[k] == null
                        ? "—"
                        : k === "rampYears"
                          ? String(m.preview.scenarios.base.inputs[k])
                          : k === "exitFcfMultiple" || k === "terminalPb"
                            ? m.preview.scenarios.base.inputs[k] + "×"
                            : percent(m.preview.scenarios.base.inputs[k])}
                    </TableCell>
                  ))}
                </TableRow>
              ))}
              <TableRow>
                <TableHead scope="row">{t("终值贡献", "Terminal contribution")}</TableHead>
                {columns.map((m) => (
                  <TableCell key={m.id}>{percent(m.preview.scenarios.base.terminalContribution)}</TableCell>
                ))}
              </TableRow>
              <TableRow>
                <TableHead scope="row">{t("计算版本", "Formula version")}</TableHead>
                {columns.map((m) => (
                  <TableCell key={m.id}>{m.preview.formulaVersion}</TableCell>
                ))}
              </TableRow>
              <TableRow>
                <TableHead scope="row">{t("数据版本", "Data version")}</TableHead>
                {columns.map((m) => (
                  <TableCell key={m.id}>
                    <code className="block max-w-[18ch] wrap-anywhere whitespace-normal">{m.preview.basis.dataVersion}</code>
                  </TableCell>
                ))}
              </TableRow>
            </TableBody>
          </Table>
        )}
      </Panel>
      {baseline.isError && <p role="alert">{t("基准设置失败", "Baseline change failed")}</p>}
      <WorkspaceSheet
        open={Boolean(detail)}
        onClose={() => setOpened(null)}
        width={780}
        title={t("保存时的模型底稿", "Saved model worksheet")}
      >
        {detail && (
          <>
            <p>
              {detail.savedAt.slice(0, 16).replace("T", " ")} UTC · {detail.preview.horizon}Y ·{" "}
              {quoteUnit(detail.preview.basis.currency).currency}
            </p>
            {detail.reason && (
              <div className="mx-saved-reason [&_p]:wrap-anywhere [&_p]:whitespace-pre-wrap">
                <h3>{t("判断理由", "Rationale")}</h3>
                <p>{detail.reason}</p>
              </div>
            )}
            <Segments
              label={t("底稿情景", "Worksheet scenario")}
              value={scenario}
              onChange={setScenario}
              options={[
                { value: "bear", label: t("保守", "Bear") },
                { value: "base", label: t("中性", "Base") },
                { value: "bull", label: t("乐观", "Bull") },
              ]}
            />
            <EvidenceTable
              label={t("逐年现金流底稿", "Annual cash-flow worksheet")}
              rows={detail.preview.scenarios[scenario].years}
              columns={[
                { label: t("年", "Year"), value: (r) => String(r.year) },
                {
                  label:
                    detail.preview.basis.family === "residual-income"
                      ? t("期末每股净资产", "Closing book / share")
                      : t("营收", "Revenue"),
                  value: (r) => quoteValue(r.closingBook ?? r.revenue, detail.preview.basis.currency, { style: "compact", locale }),
                  numeric: true,
                },
                {
                  label:
                    detail.preview.basis.family === "residual-income"
                      ? t("每股剩余收益", "Residual earnings / share")
                      : detail.preview.basis.family === "net-income"
                        ? t("净利润", "Net income")
                        : t("现金流", "Cash flow"),
                  value: (r) =>
                    quoteValue(
                      detail.preview.basis.family === "residual-income" ? r.cashflowPerShare : r.freeCashflow,
                      detail.preview.basis.currency,
                      { style: "compact", locale },
                    ),
                  numeric: true,
                },
                {
                  label: t("折现系数", "Discount factor"),
                  value: (r) => number(r.discountFactor, 4),
                  numeric: true,
                },
                {
                  label: t("每股现值", "Present value / share"),
                  value: (r) => quoteValue(r.presentValue, detail.preview.basis.currency),
                  numeric: true,
                },
              ]}
            />
            <p>
              {t("每股价值", "Value per share")}:{" "}
              {quoteValue(detail.preview.scenarios[scenario].value, detail.preview.basis.currency)}
              <ValuationFloorNote adjustment={detail.preview.scenarios[scenario].equityFloorAdjustment} />
            </p>
            <Disclosure>
              <summary>{t("冻结的输入与来源", "Frozen inputs & sources")}</summary>
              <EvidenceTable
                label={t("模型来源", "Model sources")}
                rows={detail.preview.basis.evidence ?? []}
                columns={[
                  {
                    label: t("来源字段", "Source field"),
                    value: (r) => r.field,
                  },
                  {
                    label: t("披露日期", "Published"),
                    value: (r) => r.publishedAt ?? "—",
                  },
                  {
                    label: t("文件", "Document"),
                    value: (r) =>
                      safeUrl(r.url ?? "") ? (
                        <a href={safeUrl(r.url ?? "")} target="_blank" rel="noreferrer">
                          {r.source} ↗
                        </a>
                      ) : (
                        r.source
                      ),
                  },
                ]}
              />
              {(detail.preview.references ?? []).map((r, i) => (
                <p key={i}>
                  {r.period} · {percent(r.value)} · {r.source} · {r.asOf}
                </p>
              ))}
            </Disclosure>
          </>
        )}
      </WorkspaceSheet>
    </>
  );
}
