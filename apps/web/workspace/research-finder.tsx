"use client";

import { formHelpClass, rowLinkClass } from "@/ui/workspace-primitives";
import { WorkspaceDialog } from "./overlay";
import { InputGroup, InputGroupAddon, InputGroupInput } from "@/components/ui/input-group";
import { searchInputHints } from "@/components/ui/search-input";
import { cn } from "@/lib/utils";
import type { SecuritySearchResponse, SecuritySearchResult } from "@/lib/types";
import { Search } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Button, CloseButton, buttonVariants } from "@/components/ui/button";
import { api } from "@/workspace/data";
import { Instrument, Notice, Pending, useCopy } from "./foundation";
import Link from "./link";
import { researchIndexHref, matchIndices, useIndexCatalog } from "./market-indices-data";
import { useRouteState } from "./route-state";
import { isImeComposing } from "./shortcut-platform";

/**
 * Text that Search hands to this page's finder through the address. The finder opens on it once and
 * the address drops it again in place, so the page keeps its view, filters, scroll and edits. A
 * finder closed without a choice returns focus to Search, where the reader started.
 */
export function useSearchHandover(open: (text: string) => void) {
  const { params, update } = useRouteState("replace");
  const text = params.get("find");
  const [seen, setSeen] = useState<string | null>(null);
  const [handedOver, setHandedOver] = useState(false);
  if (text !== seen) {
    setSeen(text);
    if (text) {
      setHandedOver(true);
      open(text);
    }
  }
  useEffect(() => {
    if (text) update({ find: null });
  }, [text, update]);
  return {
    closed() {
      if (!handedOver) return;
      setHandedOver(false);
      requestAnimationFrame(() => Array.from(document.querySelectorAll<HTMLElement>("[data-search-trigger]"))
        .find((element) => element.getClientRects().length)?.focus({ preventScroll: true }));
    },
    chosen() {
      setHandedOver(false);
    },
  };
}

/**
 * One search for stocks, ETFs and indices. Indices come from the local catalogue
 * as the text changes; listings are looked up when the search is submitted,
 * because each lookup calls rate-limited listing providers.
 */
export function SecurityFinder({
  opened,
  onClose,
  initial,
  onSelect,
  onSelectIndex,
}: {
  opened: boolean;
  onClose: () => void;
  initial: string;
  onSelect: (security: SecuritySearchResult) => void;
  onSelectIndex: () => void;
}) {
  const t = useCopy();
  const [text, setText] = useState(initial);
  const [search, setSearch] = useState(initial.trim());
  const [wasOpen, setWasOpen] = useState(opened);
  const controls = useRef<HTMLDivElement>(null);
  if (opened !== wasOpen) {
    setWasOpen(opened);
    if (opened) {
      setText(initial);
      setSearch(initial.trim());
    }
  }
  const currentText = text.trim();
  const showingCurrentSearch = search === currentText;
  const indices = matchIndices(useIndexCatalog(opened && currentText.length >= 2).data, currentText).slice(0, 5);
  const query = useQuery({
    queryKey: ["workspace-security-search", opened ? search : "", 3],
    enabled: opened && search.length >= 2,
    queryFn: ({ signal }) =>
      api<SecuritySearchResponse>(
        "/securities/search?q=" + encodeURIComponent(search), { signal },
      ),
    staleTime: 60_000,
    retry: 0,
  });
  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (currentText.length < 2) return;
    if (showingCurrentSearch) void query.refetch();
    else setSearch(currentText);
  }
  const results = showingCurrentSearch ? query.data?.results.slice(0, 3) ?? [] : [];
  const resultCount = results.length + indices.length;
  function moveFocus(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || isImeComposing(event)) return;
    const items = Array.from(controls.current?.querySelectorAll<HTMLElement>("input, [data-finder-result]") ?? []);
    const current = items.findIndex((item) => item === event.target);
    if (current < 0) return;
    const next = items[current + (event.key === "ArrowDown" ? 1 : -1)];
    if (!next) return;
    event.preventDefault();
    next.focus();
  }
  return (
    <WorkspaceDialog
      open={opened}
      onClose={onClose}
      title={t("搜索", "Search")}
      hideClose
      headerClassName="sr-only" bodyClassName="mx-search-body"
      width={620}
    >
      <div ref={controls} onKeyDown={moveFocus}>
        <div className="flex items-center gap-2">
          <form className="min-w-0 flex-1" onSubmit={submit} role="search">
            <InputGroup>
              <InputGroupAddon className="p-0">
                <Button type="submit" variant="default" size="icon" className="tm-finder-submit -my-px" disabled={currentText.length < 2} aria-label={t("提交搜索", "Submit search")}>
                  <Search size={18} aria-hidden="true" />
                </Button>
              </InputGroupAddon>
              <InputGroupInput
                {...searchInputHints}
                name="q"
                data-autofocus
                aria-label={t("搜索", "Search")}
                placeholder={t("代码或名称", "Ticker or name")}
                value={text}
                maxLength={100}
                onChange={(e) => {
                  const value = e.currentTarget.value;
                  setText(value);
                  if (!value.trim()) setSearch("");
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && isImeComposing(e)) e.preventDefault();
                }}
              />
            </InputGroup>
          </form>
          <CloseButton className="mx-search-close focus-visible:[outline:2px_solid_var(--ring)]! focus-visible:outline-offset-2! forced-colors:focus-visible:outline-[Highlight]! dock-viewport:size-[44px] phone-viewport:min-w-[44px] phone-viewport:min-h-[44px]" iconSize={18} aria-label={t("关闭", "Close")} onClick={onClose} />
        </div>
        <div className="sr-only" role="status">
          {resultCount > 0 ? resultCount + (resultCount === 1 ? t(" 条结果", " result") : t(" 条结果", " results")) : ""}
        </div>
        {indices.length > 0 && <ul role="list" className="mx-index-search my-3 list-none p-0" aria-label={t("指数", "Indices")}>
          {indices.map((index) => (
            <li key={index.id}>
              <Link className={cn(buttonVariants({ variant: "ghost" }), rowLinkClass + " min-h-[76px] w-full justify-between gap-4 px-0")}
                href={researchIndexHref(index)} data-finder-result onNavigate={onSelectIndex}
                aria-label={t("查看 ", "Open ") + t(index.nameZh, index.name) + " · " + (index.symbol ?? index.compiler)}>
                <Instrument ticker={t(index.nameZh, index.name)} name={index.symbol ?? index.compiler} small />
                <span className={formHelpClass}>{t("指数", "Index")}</span>
                <span>{t("查看", "Open")}</span>
              </Link>
            </li>
          ))}
        </ul>}
        {!showingCurrentSearch ? null : query.isError ? (
          <Notice tone="bad">
            {t(
              "搜索暂时不可用，请稍后重试。",
              "Search is temporarily unavailable. Please retry.",
            )}
          </Notice>
        ) : search.length >= 2 && query.isPending ? (
          <Pending compact />
        ) : results.length ? (
          <ul role="list" className="mx-finder-results mb-0 mt-5 list-none p-0" aria-label={t("股票与基金", "Stocks and funds")}>
            {results.map((r, i) => (
              <li className={rowLinkClass + " not-last:border-b not-last:border-border"} key={r.figi || r.ticker + i}>
                <Instrument ticker={r.ticker} name={r.name} small />
                <span className={formHelpClass}>{r.exchange}</span>
                <Button
                  variant={r.alreadyWatched ? "outline" : "secondary"}
                  data-finder-result
                  aria-label={t("查看 ", "Open ") + r.ticker + " · " + r.exchange}
                  onClick={() => onSelect(r)}
                >
                  {t("查看", "Open")}
                </Button>
              </li>
            ))}
          </ul>
        ) : currentText.length >= 2 && query.data && !indices.length ? (
          <p className="mx-finder-empty mt-5 mr-0 mb-1 ml-0 text-muted-foreground" role="status">
            {t("没有找到“", "No results for “") + search + "”"}
          </p>
        ) : null}
      </div>
    </WorkspaceDialog>
  );
}
