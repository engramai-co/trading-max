"use client";

import { Fragment, useCallback, useEffect, useId, useRef, useState } from "react";
import { ArrowRight, type LucideIcon } from "lucide-react";
import { Button, CloseButton } from "@/components/ui/button";
import { Command, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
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

// cmdk auto-selects an item when its controlled value is empty.
const noSelection = "__no_selection__";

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
  const keyboard = useRef(false);
  const [selection, setSelection] = useState<string>();
  const selectedExists = results.some((item) => item.href === selection);
  if (selection && selection !== noSelection && !selectedExists) setSelection(noSelection);
  const first = results[0];
  const implicit = first && (allowImplicitFallback || (first.group !== "holdings" && first.group !== "securities")) ? first.href : noSelection;
  const selected = selection === undefined ? implicit : selectedExists ? selection : noSelection;
  const selectedId = selected === noSelection ? undefined : id + encodeURIComponent(selected);
  useEffect(() => {
    if (open && selectedId) document.getElementById(selectedId)?.scrollIntoView({ block: "nearest" });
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
      <Command
        ref={fitMobileViewport}
        className="flex flex-col [min-block-size:calc(var(--command-size)+5rem)] [min-inline-size:0]"
        label={searchLabel}
        shouldFilter={false}
        value={selected}
        onValueChange={setSelection}
        disablePointerSelection
        vimBindings={false}
      >
        <div data-slot="command-search" className="flex-none [margin-inline-end:calc(var(--command-size)+8px)]" role="search" aria-label={searchLabel}>
          <CommandInput
            {...searchInputHints}
            ref={focusInput}
            name="q"
            value={query}
            aria-activedescendant={selectedId}
            maxLength={160}
            placeholder={t("页面、代码或名称", "Page, ticker or name")}
            onKeyDown={(event) => {
              // Leave the IME's default editing action intact. cmdk must not
              // see the confirming Enter before composition finishes.
              if (isImeComposing(event)) {
                event.stopPropagation();
                return;
              }
              // Keep text-editing keys and OS shortcuts ahead of cmdk.
              if (event.key === "Home" || event.key === "End" ||
                  ((event.key === "ArrowDown" || event.key === "ArrowUp") && (event.altKey || event.metaKey))) {
                event.stopPropagation();
                return;
              }
              if (event.key === "Enter") {
                keyboard.current = true;
                queueMicrotask(() => { keyboard.current = false; });
              }
            }}
            onChange={(event) => {
              setSelection(undefined);
              onQueryChange(event.currentTarget.value);
            }}
          />
        </div>
        <CommandList
          className="my-[16px] mx-[-5px] [max-block-size:370px] overflow-auto overscroll-contain dock-viewport:flex-auto dock-viewport:[max-block-size:none] [&_[cmdk-list-sizer]]:grid [&_[cmdk-list-sizer]]:gap-[3px]"
          label={t("搜索结果", "Search results")}
        >
          {Array.from(grouped, ([group, items]) => (
            <CommandGroup
              key={group} heading={groups[group]}
              className="[&_[cmdk-group-heading]]:[padding:12px_12px_8px] [&_[cmdk-group-heading]]:text-muted-foreground [&_[cmdk-group-heading]]:text-[0.75rem] [&_[cmdk-group-heading]]:font-[550] [&:first-child_[cmdk-group-heading]]:pt-0 [&_[cmdk-group-items]]:grid [&_[cmdk-group-items]]:gap-[3px]"
            >
              {items.map((item) => (
                <CommandItem
                  key={item.href}
                  value={item.href}
                  asChild
                  onSelect={() => onSelect(item, keyboard.current)}
                >
                  <div className={resultClass} id={id + encodeURIComponent(item.href)} onMouseDown={(event) => event.preventDefault()}>
                    <item.Icon size={20} aria-hidden="true" />
                    <span className="flex-1 [min-inline-size:0] wrap-anywhere">
                      <strong className="block text-[0.875rem] font-semibold"><SearchHighlight text={item.label} query={query} /></strong>
                      {item.detail && <small className="block [margin-block-start:4px] text-muted-foreground text-[0.75rem]"><SearchHighlight text={item.detail} query={query} /></small>}
                    </span>
                    <ArrowRight size={16} aria-hidden="true" />
                  </div>
                </CommandItem>
              ))}
            </CommandGroup>
          ))}
        </CommandList>
      </Command>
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
