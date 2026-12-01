"use client";

import { Fragment, useCallback, useEffect, useId, useRef, useState } from "react";
import { ArrowRight, type LucideIcon } from "lucide-react";
import { Button, CloseButton } from "@/components/ui/button";
import { CommandGroup, CommandInput, CommandList, CommandOption } from "@/components/ui/command";
import { searchInputHints } from "@/components/ui/search-input";
import { highlightParts, type SearchResult } from "./command-search";
import { StatusMessage, useCopy } from "./foundation";
import { WorkspaceDialog } from "./overlay";
import { isImeComposing } from "./shortcut-platform";

export type CommandResult = Omit<SearchResult, "group"> & {
  group: SearchResult["group"] | "holdings" | "securities";
  Icon: LucideIcon;
  replace?: boolean;
};

const dialogClass = [
  "tm-command-dialog [--command-size:2.5rem] pointer-coarse:[--command-size:2.75rem]",
  "[--command-top:var(--tm-overlay-padding)] [--command-bottom:var(--tm-overlay-padding)] [--command-left:var(--tm-overlay-padding)] [--command-right:var(--tm-overlay-padding)]",
  "dock-viewport:[--command-top:max(var(--tm-overlay-padding),var(--shell-safe-top))] dock-viewport:[--command-bottom:max(var(--tm-overlay-padding),var(--shell-safe-bottom))]",
  "dock-viewport:[--command-left:max(var(--tm-overlay-padding),var(--shell-safe-left))] dock-viewport:[--command-right:max(var(--tm-overlay-padding),var(--shell-safe-right))]",
  "dock-viewport:[inset:var(--command-viewport-top,0px)_0_auto] dock-viewport:w-full dock-viewport:max-h-none",
  "dock-viewport:[border:0] dock-viewport:rounded-none dock-viewport:[--tm-dialog-transform:none]",
  "dock-viewport:h-screen dock-viewport:supports-[height:100dvh]:h-[min(100dvh,var(--command-viewport-height,100dvh))]",
].join(" ");

const resultClass = [
  "flex cursor-pointer items-center gap-[12px] [min-block-size:var(--command-size)] px-[12px] py-[10px] has-[small]:py-[12px] rounded-(--radius-menu-item) text-foreground",
  "[&>svg]:flex-none hover:bg-accent data-[selected=true]:bg-selection",
  "data-[selected=true]:[outline:2px_solid_var(--ring)] data-[selected=true]:outline-offset-[-2px] forced-colors:data-[selected=true]:outline-[Highlight]",
].join(" ");

const statusLineClass = "flex flex-none gap-[8px] text-muted-foreground text-[0.75rem]";
const statusClass = `${statusLineClass} items-center flex-wrap [margin-block:12px] wrap-anywhere`;

function SearchHighlight({ text, query }: { text: string; query: string }) {
  return highlightParts(text, query).map((part, index) => part.match
    ? <mark key={index} className="bg-transparent text-link font-bold">{part.text}</mark>
    : <Fragment key={index}>{part.text}</Fragment>);
}

function fitMobileViewport(element: HTMLDivElement | null) {
  const dialog = element?.closest<HTMLElement>(".tm-command-dialog");
  const viewport = window.visualViewport;
  if (!dialog || !viewport) return;
  const update = () => {
    // iOS can shrink and pan the visual viewport for the keyboard while
    // leaving dvh unchanged. Leave pinch zoom under the browser's control.
    if (viewport.scale !== 1) {
      dialog.style.removeProperty("--command-viewport-height");
      dialog.style.removeProperty("--command-viewport-top");
      return;
    }
    dialog.style.setProperty("--command-viewport-height", `${viewport.height}px`);
    dialog.style.setProperty("--command-viewport-top", `${viewport.offsetTop}px`);
  };
  update();
  viewport.addEventListener("resize", update);
  viewport.addEventListener("scroll", update);
  return () => {
    viewport.removeEventListener("resize", update);
    viewport.removeEventListener("scroll", update);
  };
}

export function CommandPalette({
  open, onClose, query, onQueryChange, results, onSelect, allowImplicitFallback, matchCount,
  searchHint, noResults, providerMessage, providerNotice, onRetry, onClearRecent,
}: {
  open: boolean;
  onClose: () => void;
  query: string;
  onQueryChange: (query: string) => void;
  results: CommandResult[];
  onSelect: (item: CommandResult, keyboard: boolean) => void;
  allowImplicitFallback: boolean;
  matchCount?: number;
  searchHint?: string;
  noResults?: string;
  providerMessage?: string;
  providerNotice?: string;
  onRetry?: () => void;
  onClearRecent?: () => void;
}) {
  const t = useCopy();
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const focusInput = useCallback((node: HTMLInputElement | null) => {
    input.current = node;
    // The dialog's deferred initial focus can miss input immediately after the shortcut.
    if (open) node?.focus({ preventScroll: true });
  }, [open]);
  // undefined follows the implicit result. null keeps selection empty after
  // an explicitly selected result disappears during an asynchronous update.
  const [selection, setSelection] = useState<string | null>();
  const explicit = results.find((item) => item.href === selection);
  if (selection && !explicit) setSelection(null);
  const first = results[0];
  const selected = selection === undefined && first &&
    (allowImplicitFallback || (first.group !== "holdings" && first.group !== "securities"))
    ? first : explicit;
  const selectedId = selected ? id + encodeURIComponent(selected.href) : undefined;
  useEffect(() => {
    if (!open || !selectedId) return;
    const option = document.getElementById(selectedId);
    if (option && option === option.parentElement?.firstElementChild) {
      option.parentElement.previousElementSibling?.scrollIntoView({ block: "nearest" });
    }
    option?.scrollIntoView({ block: "nearest" });
  }, [open, selectedId]);

  const searchLabel = t("搜索", "Search");
  const groups = {
    recent: t("最近访问", "Recent"),
    pages: t("页面", "Pages"),
    research: t("研究清单", "Research list"),
    indices: t("指数", "Indices"),
    holdings: t("持仓", "Holdings"),
    securities: t("全部证券", "All securities"),
  };
  const grouped = new Map<CommandResult["group"], CommandResult[]>();
  for (const item of results) {
    const group = grouped.get(item.group);
    if (group) group.push(item);
    else grouped.set(item.group, [item]);
  }
  function selectWithKeyboard(event: React.KeyboardEvent<HTMLDivElement>) {
    if (event.defaultPrevented || isImeComposing(event)) return;
    const { key } = event;
    const inputFocused = event.target === input.current;
    if (key === "Enter") {
      event.preventDefault();
      if (selected) onSelect(selected, inputFocused);
      return;
    }
    if (key !== "ArrowDown" && key !== "ArrowUp" && key !== "Home" && key !== "End") return;
    event.preventDefault();
    const groupsInOrder = Array.from(grouped.values());
    const items = groupsInOrder.flat();
    const forward = key === "ArrowDown";
    const step = forward ? 1 : -1;
    let next: CommandResult | undefined;
    if (key === "Home" || key === "End" || event.metaKey) {
      next = key === "Home" || key === "ArrowUp" ? items[0] : items.at(-1);
    } else {
      if (event.altKey && selected) {
        const groupIndex = groupsInOrder.findIndex(group => group[0].group === selected.group);
        next = groupsInOrder[groupIndex + step]?.[0];
      }
      const index = selected ? items.indexOf(selected) : -1;
      next ??= items[index + step];
    }
    if (!next || next === selected) return;
    if (event.target === event.currentTarget) input.current?.focus({ preventScroll: true });
    setSelection(next.href);
  }
  const reading = searchHint ?? noResults ?? (matchCount === undefined || matchCount === 0 ? undefined
    : matchCount + (matchCount === 1 ? t(" 项结果", " result") : t(" 项结果", " results")));
  const announcement = [providerMessage, reading].filter(Boolean).join(" ");

  return (
    <WorkspaceDialog
      open={open}
      onClose={onClose}
      initialFocus={input}
      finalFocus={false}
      onClosed={() => {
        onQueryChange("");
        setSelection(undefined);
      }}
      title={searchLabel}
      hideClose
      className={dialogClass}
      headerClassName="sr-only"
      bodyClassName="relative flex flex-auto flex-col [padding:var(--command-top)_var(--command-right)_var(--command-bottom)_var(--command-left)]"
      width={600}
    >
      <StatusMessage message={announcement} />
      <div
        ref={fitMobileViewport}
        data-slot="command"
        className="flex flex-col [min-block-size:calc(var(--command-size)+5rem)] [min-inline-size:0]"
        tabIndex={-1}
        onKeyDown={selectWithKeyboard}
      >
        <div data-slot="command-search" className="flex-none [margin-inline-end:calc(var(--command-size)+8px)]" role="search" aria-label={searchLabel}>
          <CommandInput
            {...searchInputHints}
            ref={focusInput}
            name="q"
            value={query}
            aria-label={searchLabel}
            aria-controls={id + "-results"}
            aria-expanded={open}
            aria-activedescendant={selectedId}
            maxLength={160}
            placeholder={t("页面、代码或名称", "Page, ticker or name")}
            onKeyDown={(event) => {
              // Leave composition confirmation and native text editing in the
              // field, including Safari's late IME-confirming keydown.
              if (isImeComposing(event) || event.key === "Home" || event.key === "End" ||
                  ((event.key === "ArrowDown" || event.key === "ArrowUp") && (event.altKey || event.metaKey))) {
                event.stopPropagation();
              }
            }}
            onChange={(event) => {
              setSelection(undefined);
              onQueryChange(event.currentTarget.value);
            }}
          />
        </div>
        <CommandList
          className="my-[16px] mx-[-5px] [max-block-size:370px] overflow-auto overscroll-contain dock-viewport:flex-auto dock-viewport:[max-block-size:none]"
          id={id + "-results"}
          aria-label={t("搜索结果", "Search results")}
        >
          {Array.from(grouped, ([group, items]) => (
            <CommandGroup key={group} heading={groups[group]} headingId={id + "-" + group}>
              {items.map((item) => (
                <CommandOption
                  key={item.href}
                  id={id + encodeURIComponent(item.href)}
                  className={resultClass}
                  selected={selected === item}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => {
                    setSelection(item.href);
                    onSelect(item, false);
                  }}
                >
                  <item.Icon size={20} aria-hidden="true" />
                  <span className="flex-1 [min-inline-size:0] wrap-anywhere">
                    <strong className="block text-[0.875rem] font-semibold"><SearchHighlight text={item.label} query={query} /></strong>
                    {item.detail && <small className="block [margin-block-start:4px] text-muted-foreground text-[0.75rem]"><SearchHighlight text={item.detail} query={query} /></small>}
                  </span>
                  <ArrowRight size={16} aria-hidden="true" />
                </CommandOption>
              ))}
            </CommandGroup>
          ))}
        </CommandList>
      </div>
      <CloseButton className="absolute [inset-block-start:var(--command-top)] [inset-inline-end:var(--command-right)]" iconSize={18} aria-label={t("关闭", "Close")} onClick={onClose} />
      {reading && (searchHint || noResults) && <p className={statusClass} aria-hidden="true">{reading}</p>}
      {providerNotice && (
        <div className={statusClass}>
          <span aria-hidden="true">{providerNotice}</span>
          {onRetry && <Button variant="ghost" onClick={() => {
            input.current?.focus({ preventScroll: true });
            onRetry();
          }}>{t("重试", "Retry")}</Button>}
        </div>
      )}
      {onClearRecent && <div className={`${statusLineClass} justify-end [margin-block-end:12px]`}>
        <Button variant="link" className="text-xs" onClick={() => {
          input.current?.focus({ preventScroll: true });
          onClearRecent();
        }}>{t("清除最近访问", "Clear recent")}</Button>
      </div>}
      <div className={`${statusLineClass} justify-between [padding-block-start:12px] [border-block-start:1px_solid_var(--border)] dock-viewport:hidden`}>
        <span>{t("↑ ↓ 选择 · Enter 打开", "↑ ↓ navigate · Enter open")}</span>
        <span>Esc {t("关闭", "close")}</span>
      </div>
    </WorkspaceDialog>
  );
}
