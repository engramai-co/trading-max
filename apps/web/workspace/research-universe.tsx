"use client";

import { formHelpClass, statusDotClass } from "@/ui/workspace-primitives";
import { SearchInput } from "@/components/ui/search-input";
import { cn } from "@/lib/utils";

import type { ResearchShell } from "@/lib/types";
import { Checkbox } from "@/components/ui/checkbox";
import { Check, Pin, Search } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Button, buttonVariants } from "@/components/ui/button";
import { evidenceNoticesQuery } from "./evidence-notices";
import { evidenceDotClass } from "./research-styles";
import { Instrument, useCopy } from "./foundation";
import Link from "./link";
import {
  indexDirectory, researchIndexHref, matchIndices, useIndexCatalog, type IndexIdentity,
} from "./market-indices-data";
import { useListedIndices } from "./listed-indices";
import { SelectPicker } from "./picker";
import { useRouteState } from "./route-state";

const watchlistItemClass = cn(
  buttonVariants({ variant: "ghost" }),
  "mx-watchlist-item flex w-full justify-start px-2 py-[11px] text-left font-normal whitespace-normal aria-[current=page]:bg-selection",
  "[&_.mx-monogram]:size-[30px] [&_.mx-monogram]:text-[12px] [&_.mx-instrument-name]:max-w-[113px] [&_.mx-instrument]:gap-2 aria-[current]:[&_.mx-instrument-name]:text-foreground",
);

type ResearchInstrument = ResearchShell["instruments"][number];

/** Filter and order of the research list; the visible order also drives previous/next. */
export function useResearchUniverse(instruments: ResearchInstrument[]) {
  const [filter, setFilter] = useState("");
  const [heldOnly, setHeldOnly] = useState(false);
  const [category, setCategory] = useState("all");
  const [listSort, setListSort] = useState("held");
  const displayed = instruments
    .filter(
      (i) =>
        (i.watchlisted !== false || i.held) &&
        (!heldOnly || i.held) &&
        (category === "all" || i.categoryId === category) &&
        (i.ticker + i.name).toLowerCase().includes(filter.trim().toLowerCase()),
    )
    .sort((a, b) =>
      listSort === "az"
        ? a.ticker.localeCompare(b.ticker)
        : Number(b.held) - Number(a.held) || Number(Boolean(a.isFund)) - Number(Boolean(b.isFund))
          || (a.isFund ? a.ticker.localeCompare(b.ticker) : a.order - b.order),
    );
  return {
    filter,
    setFilter,
    heldOnly,
    setHeldOnly,
    category,
    setCategory,
    listSort,
    setListSort,
    displayed,
  };
}

export function UniverseHeading({
  hideTitle,
  wide,
  pinned,
  onPin,
  onSearch,
}: {
  hideTitle?: boolean;
  wide: boolean;
  pinned: boolean;
  onPin: () => void;
  onSearch: () => void;
}) {
  const t = useCopy();
  return (
    <span className="mx-universe-heading mb-3.5 flex items-center justify-between gap-4 text-[14px] font-semibold [.tm-overlay-header_&]:mb-0">
      {!hideTitle && <span>{t("研究清单", "Research list")}</span>}
      <span className="flex shrink-0 flex-wrap items-center gap-1">
        {wide && (
          <Button
            aria-label={
              pinned
                ? t("取消固定研究清单", "Unpin research list")
                : t("固定研究清单", "Pin research list")
            }
            aria-pressed={pinned}
            variant={pinned ? "secondary" : "ghost"}
            size="icon"
            className={pinned ? "text-link" : undefined}
            onClick={onPin}
          >
            <Pin size={18} fill={pinned ? "currentColor" : "none"} aria-hidden="true" />
          </Button>
        )}
        <Button
          aria-label={t("搜索", "Search")}
          variant="ghost"
          size="icon"
          onClick={onSearch}
        >
          <Search size={18} aria-hidden="true" />
        </Button>
      </span>
    </span>
  );
}

export function UniverseList({
  state: {
    filter,
    setFilter,
    heldOnly,
    setHeldOnly,
    category,
    setCategory,
    listSort,
    setListSort,
    displayed,
  },
  categories,
  instruments,
  ticker,
  indexId,
  onSelect,
  onNavigateToIndex,
}: {
  state: ReturnType<typeof useResearchUniverse>;
  categories: ResearchShell["watchlistCategories"];
  instruments: ResearchInstrument[];
  ticker: string;
  /** The index open beside the list, if any. */
  indexId?: string;
  onSelect: (ticker: string) => void;
  onNavigateToIndex: () => void;
}) {
  const t = useCopy();
  const { params } = useRouteState();
  const listed = useListedIndices();
  const notices = useQuery(evidenceNoticesQuery).data?.notices;
  const isIndexCategory = category === "indices";
  const query = filter.trim();
  const showIndices = !heldOnly && (category === "all" || isIndexCategory);
  const catalog = useIndexCatalog(showIndices && (listed.ids.length > 0 || isIndexCategory || query.length >= 2));
  const inList = listed.ids
    .map((id) => catalog.data?.find((index) => index.id === id))
    .filter((index): index is IndexIdentity => index !== undefined);
  // Listed indices sit in the list like stocks and funds; a filter also finds other indices.
  const indices = !showIndices ? []
    : isIndexCategory && !query ? indexDirectory(catalog.data, listed.ids)
    : query ? matchIndices(catalog.data, query).slice(0, isIndexCategory ? 60 : 5 + inList.length)
    : inList;
  const order = (a: (typeof indices)[number], b: (typeof indices)[number]) =>
    Number(listed.has(b.id)) - Number(listed.has(a.id));
  return (
    <>
      <SearchInput
        aria-label={t("筛选研究清单", "Filter research list")}
        placeholder={t("筛选", "Filter")}
        value={filter}
        onChange={(e) => setFilter(e.currentTarget.value)}
        leading={<Search aria-hidden="true" size={16} />}
      />
      <SelectPicker
        style={{ marginTop: 10 }}
        aria-label={t("研究分类", "Research category")}
        value={category}
        onChange={(v) => setCategory(v ?? "all")}
        options={[
          { value: "all", label: t("全部分类", "All categories") },
          { value: "indices", label: t("指数", "Indices") },
          ...(categories).map((c) => ({
            value: c.id,
            label:
              t(c.labelZh, c.labelEn) +
              " · " +
              instruments.filter((i) => i.categoryId === c.id).length,
          })),
        ]}
      />
      <SelectPicker
        style={{ marginTop: 10 }}
        aria-label={t("研究清单排序", "Research list order")}
        value={listSort}
        onChange={(v) => setListSort(v ?? "held")}
        options={[
          { value: "held", label: t("持仓优先", "Held first") },
          { value: "az", label: t("代码 A–Z", "Ticker A–Z") },
        ]}
      />
      <Checkbox
        className="mt-mx-md"
        checked={heldOnly}
        disabled={isIndexCategory}
        onCheckedChange={(checked) => setHeldOnly(checked)}
        label={t("仅看持仓", "Holdings only")}
      />
      <ul className="mx-watchlist mx-[-13px] mt-[11px] mb-0 max-h-[calc(100dvh-360px)] min-h-[200px] list-none overflow-y-auto scroll-p-[4px] p-1" role="list">
        {!isIndexCategory && displayed.map((i) => {
          const destination = new URLSearchParams(params);
          destination.set("ticker", i.ticker);
          destination.delete("find");
          if (indexId !== undefined) {
            destination.delete("type");
            destination.delete("index");
            destination.delete("view");
          }
          return (
            <li key={i.ticker}>
              <Link
                className={watchlistItemClass}
                aria-current={ticker === i.ticker ? "page" : undefined}
                href={"/research?" + destination.toString()}
                prefetch={false}
                onNavigate={(event) => {
                  event.preventDefault();
                  onSelect(i.ticker);
                }}
              >
                <Instrument ticker={i.ticker} name={i.name} small />
                {notices?.some((notice) => notice.ticker === i.ticker.toUpperCase()) && (
                  <span className={evidenceDotClass} role="img" aria-label={t("有新证据", "New evidence")} />
                )}
                {i.held && (
                  <span className={statusDotClass} role="img" aria-label={t("已持有", "Held")} />
                )}
                {ticker === i.ticker && <Check className="ml-auto" size={14} aria-hidden="true" />}
              </Link>
            </li>
          );
        })}
        {indices.toSorted(order).map((index) => (
          <li key={index.id}>
            <Link
              className={watchlistItemClass}
              aria-current={indexId === index.id ? "page" : undefined}
              href={researchIndexHref(index)}
              onNavigate={onNavigateToIndex}
            >
              <Instrument ticker={t(index.nameZh, index.name)} name={index.symbol ?? index.compiler} small />
              <span className={formHelpClass}>{t("指数", "Index")}</span>
              {indexId === index.id && <Check size={14} aria-hidden="true" />}
            </Link>
          </li>
        ))}
      </ul>
      {(isIndexCategory || !displayed.length) && !indices.length && (
        <p className={formHelpClass}>
          {t("没有匹配项", "No matches")}
        </p>
      )}
    </>
  );
}
