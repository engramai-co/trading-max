"use client";

import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { useColorScheme } from "@/components/color-scheme-provider";
import { Button, buttonVariants } from "@/components/ui/button";
import { isColorScheme } from "@/lib/color-scheme";
import { MEDIA_QUERIES } from "@/lib/breakpoints";
import { useBreakpoint, useOs } from "@/lib/hooks";
import {
  ChartColumnIncreasing,
  ChartLine,
  ChartPie,
  Check,
  Contrast,
  Ellipsis,
  Globe,
  Grid2X2,
  History,
  Layers2,
  Moon,
  PanelsTopLeft,
  Search,
  Settings,
  Sun,
} from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import Link from "./link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState, type FocusEvent } from "react";
import { useLocale } from "@/components/locale-provider";
import type { ResearchShell } from "@/lib/types";
import { BrandMark } from "@/ui/brand-mark";
import { api } from "@/workspace/data";
import { OverlayPopupContainer } from "./overlay";
import { useEvidenceHighlight } from "./assistant/highlight";
import { AssistantEntry, AssistantPanel } from "./assistant/shell";
import { useAssistant } from "./assistant/context";
import { useWorkspaceProfile } from "./profile";
import { Tip, Tag, useCopy } from "./foundation";
import { isImeComposing } from "./shortcut-platform";

import { researchShellKey } from "@/lib/dashboard-query";
import { useBuildNavigation } from "@/ui/publication-provider";
import { desktopPage, presentationLink } from "./desktop-routing";
import { DesktopStatus } from "./desktop-surfaces";
import { documentTitle, useDocumentTitle } from "./document-title";
import { useBrowserOnline } from "@/ui/query-client";
import { useIndexCatalog } from "./market-indices-data";
import { useListedIndices } from "./listed-indices";
import { NavigationGroup, NavigationHint, NavigationIcon, mobileDockLink, railLink, shellFocus, skipLink } from "./navigation-group";
import {
  findsSecurity, needsSecurity, pageAliases, recentVisit, rememberVisit, searchWorkspace,
  type SearchIndex, type SearchResult,
} from "./command-search";
import { CommandPalette, type CommandResult } from "./command-palette";

const workspace = [
  "mx-app min-h-dvh [--shell-rail-width:76px] [--shell-page-gutter:34px] [--shell-page-top:20px] [--shell-page-bottom:44px]",
  "min-[1600px]:[--shell-page-gutter:48px] min-[1600px]:[--shell-page-top:24px] min-[1600px]:[--shell-page-bottom:48px]",
  "compact-viewport:[--shell-page-gutter:26px] compact-viewport:[--shell-page-top:16px] compact-viewport:[--shell-page-bottom:26px]",
  "dock-viewport:[--shell-rail-width:0px] dock-viewport:[--shell-page-gutter:18px] dock-viewport:[--shell-page-top:26px] dock-viewport:[--shell-page-bottom:32px]",
  "phone-viewport:[--shell-page-gutter:var(--mx-space-panel)] phone-viewport:[--shell-page-top:var(--mx-space-panel)]",
  "print:min-h-0",
].join(" ");

const sidebar = [
  "mx-sidebar fixed inset-y-0 left-0 z-(--z-nav) flex [inline-size:var(--shell-rail-width)] flex-col overflow-y-auto",
  "[scroll-padding-block:8px] [border-inline-end:1px_solid_var(--sidebar-border)] bg-sidebar px-[12px] pt-mx-lg pb-mx-md text-sidebar-foreground",
  "dock-viewport:hidden app-chrome:pt-[36px] print:hidden",
].join(" ");

const topbar = [
  "mx-topbar sticky inset-bs-0 z-(--z-sticky) flex [min-block-size:var(--shell-topbar-height)] items-center justify-between gap-[14px]",
  "[border-bottom:1px_solid_transparent] bg-background px-(--shell-page-gutter) motion-safe:[transition:border-color_var(--motion-fast)]",
  "in-[html[data-scrolled]]:border-b-border",
  "dock-viewport:gap-[8px] dock-viewport:pt-(--shell-safe-top) dock-viewport:pl-[max(8px,var(--shell-safe-left))] dock-viewport:pr-[max(8px,var(--shell-safe-right))]",
  "landscape-dock:inset-bs-[calc(var(--shell-sticky-height)-var(--shell-topbar-height))]",
  "app-chrome:z-[120] app-chrome:has-[:is(.mx-assistant-trigger,.mx-tag)]:pt-[28px] print:hidden",
].join(" ");

const topbarTitle = [
  "block truncate font-semibold opacity-0 [transform:translateY(4px)] motion-safe:[transition:opacity_var(--motion-base),transform_var(--motion-base)] motion-reduce:[transition:opacity_var(--motion-exit)]",
  "in-[html[data-scrolled]]:opacity-100 in-[html[data-scrolled]]:[transform:none] motion-reduce:[transform:none]",
].join(" ");

const topbarPreference = "mx-topbar-preference dock-viewport:hidden!";
const menuContent = [
  "[max-inline-size:min(var(--available-width,100vw),calc(100vw-max(8px,var(--shell-safe-left))-max(8px,var(--shell-safe-right))))]",
  "[max-block-size:min(var(--available-height,100dvh),calc(100dvh-var(--shell-topbar-height)-var(--shell-dock-clearance)-8px))]",
].join(" ");
const menuItem = "[min-block-size:36px] pointer-coarse:[min-block-size:44px] [overflow-wrap:anywhere] outline-offset-2 " + shellFocus;

const main = [
  "m-auto [max-inline-size:1800px] [padding-block:var(--shell-page-top)_var(--shell-page-bottom)]",
  "pl-[max(var(--shell-page-gutter),var(--shell-safe-left))] pr-[max(var(--shell-page-gutter),var(--shell-safe-right))]",
  "[min-block-size:calc(100dvh-var(--shell-topbar-height)-var(--shell-dock-clearance))] outline-none",
  "phone-viewport:text-[length:var(--mx-text-body)] phone-viewport:font-normal phone-viewport:leading-[1.5]",
  "print:[max-inline-size:none] print:[min-block-size:0] print:p-0",
].join(" ");

const mobileDock = [
  "mx-mobile-dock hidden dock-viewport:fixed dock-viewport:inset-x-0 dock-viewport:bottom-0 dock-viewport:z-(--z-nav) dock-viewport:flex dock-viewport:max-w-dvw",
  "dock-viewport:[border-top:1px_solid_var(--border)]",
  "dock-viewport:bg-background dock-viewport:supports-[background:color-mix(in_srgb,black,white)]:bg-[color-mix(in_srgb,var(--background)_86%,transparent)]",
  "dock-viewport:[-webkit-backdrop-filter:blur(16px)] dock-viewport:[backdrop-filter:blur(16px)]",
  "dock-viewport:pt-[5px] dock-viewport:pb-[calc(6px+var(--shell-safe-bottom))]",
  "dock-viewport:pl-[max(8px,var(--shell-safe-left))] dock-viewport:pr-[max(8px,var(--shell-safe-right))]",
  "narrow-english-dock:pl-(--shell-safe-left) narrow-english-dock:pr-(--shell-safe-right)",
  "landscape-dock:pt-px landscape-dock:pb-[calc(2px+var(--shell-safe-bottom))] print:hidden!",
].join(" ");

function SearchRouteObserver({ onChange }: { onChange: (search: string) => void }) {
  const params = useSearchParams();
  const search = params.toString();
  useEffect(() => onChange(search), [onChange, search]);
  return null;
}

export function WorkspaceShell({ children, desktop = false, localWorkspace = false, demonstration = false }: { children: React.ReactNode; desktop?: boolean; localWorkspace?: boolean; demonstration?: boolean }) {
  const t = useCopy();
  const assistant = useAssistant();
  const compactAssistant = useBreakpoint("compactDesktop");
  const assistantOverlay = compactAssistant && assistant.open;
  // Search names each page as the visible navigation does: the dock's short names wherever the dock shows.
  const dock = useBreakpoint("phoneDock");
  const actualPathname = usePathname();
  const [routeSearch, setRouteSearch] = useState("");
  const params = new URLSearchParams(routeSearch);
  const pathname = desktop ? "/" + (desktopPage(actualPathname) ?? "") : actualPathname;
  useEvidenceHighlight(pathname, routeSearch);
  const profile = useWorkspaceProfile();
  const router = useRouter();
  const navigateBuild = useBuildNavigation();
  const { locale, setLocale } = useLocale();
  const { colorScheme, osColorScheme, setColorScheme } = useColorScheme();
  const os = useOs();
  const appleKeyboard = os === "macos" || os === "ios";
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [history, setHistory] = useState<{ scope: string | null; visit: string; items: SearchResult[] }>({ scope: null, visit: "", items: [] });
  const topbarRef = useRef<HTMLElement>(null);
  const dockRef = useRef<HTMLElement>(null);
  const popupContainer = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const dock = dockRef.current;
    if (!dock) return;
    const root = document.documentElement;
    const update = () => root.style.setProperty("--shell-measured-dock-height", dock.offsetHeight + "px");
    const observer = new ResizeObserver(update);
    observer.observe(dock, { box: "border-box" });
    update();
    return () => {
      observer.disconnect();
      root.style.removeProperty("--shell-measured-dock-height");
    };
  }, []);
  const focusFrame = useRef(0);
  useEffect(() => () => cancelAnimationFrame(focusFrame.current), []);
  const mainRef = useRef<HTMLElement>(null);
  const pendingSearchFocus = useRef<{ pathname: string; search: string } | null>(null);
  const searchOpener = useRef<HTMLElement | null>(null);
  const restoreSearchFocus = useRef(false);
  const navigation = [
    {
      href: "/",
      label: t("组合总览", "Overview"),
      // Six dock cells are about 47px wide on a 320px phone; every name, Research
      // and Holdings included, is checked to fit there.
      mobileLabel: t("总览", "Home"),
      icon: Grid2X2,
      group: 0,
    },
    {
      href: "/holdings",
      label: t("持仓与穿透", "Holdings"),
      mobileLabel: t("持仓", "Holdings"),
      icon: ChartPie,
      group: 0,
    },
    {
      href: "/analytics",
      label: t("收益与风险", "Performance"),
      mobileLabel: t("收益", "Returns"),
      icon: ChartLine,
      group: 0,
    },
    {
      href: "/sectors",
      label: t("市场", "Markets"),
      mobileLabel: t("市场", "Markets"),
      icon: PanelsTopLeft,
      group: 1,
    },
    {
      href: "/research",
      label: t("研究", "Research"),
      mobileLabel: t("研究", "Research"),
      icon: ChartColumnIncreasing,
      group: 1,
    },
    {
      href: "/review",
      label: t("投资复盘", "Review"),
      mobileLabel: t("复盘", "Review"),
      icon: History,
      group: 1,
    },
    {
      href: "/health",
      label: t("数据状态", "Data status"),
      mobileLabel: t("数据状态", "Data status"),
      icon: Layers2,
      group: 2,
    },
    {
      href: "/settings",
      label: t("设置", "Settings"),
      mobileLabel: t("设置", "Settings"),
      icon: Settings,
      group: 2,
    },
  ];
  const active = navigation.find((n) =>
    n.href === "/"
      ? pathname === "/"
      : pathname.startsWith(n.href) ||
        (n.href === "/review" && pathname === "/account-analysis"),
  );
  useEffect(() => {
    function handle(event: KeyboardEvent) {
      if (!isImeComposing(event) && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        if (!event.repeat) {
          if (!searchOpen) {
            pendingSearchFocus.current = null;
            searchOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
          }
          restoreSearchFocus.current = searchOpen;
          setSearchOpen(!searchOpen);
        }
      }
    }
    window.addEventListener("keydown", handle);
    return () => window.removeEventListener("keydown", handle);
  }, [searchOpen]);
  // The title moves into the bar once the large heading scrolls away.
  // Short landscape also tracks direction for Safari's sticky header.
  useEffect(() => {
    const root = document.documentElement;
    const topbar = topbarRef.current;
    const shortLandscape = window.matchMedia(MEDIA_QUERIES.shortLandscapeDock);
    let frame = 0;
    let previousY = window.scrollY;
    const update = () => {
      frame = 0;
      root.toggleAttribute("data-scrolled", window.scrollY > 56);
      if (!shortLandscape.matches || !topbar) return;
      // Ignore rubber-band overscroll when reading the scroll direction.
      const y = Math.max(0, Math.min(window.scrollY, root.scrollHeight - window.innerHeight));
      if (y !== previousY) topbar.toggleAttribute("data-scroll-down", y > previousY && y >= topbar.offsetHeight);
      previousY = y;
    };
    const reset = () => {
      previousY = window.scrollY;
      topbar?.removeAttribute("data-scroll-down");
    };
    const schedule = () => { if (!frame) frame = requestAnimationFrame(update); };
    update();
    window.addEventListener("scroll", schedule, { passive: true });
    shortLandscape.addEventListener("change", reset);
    return () => {
      window.removeEventListener("scroll", schedule);
      shortLandscape.removeEventListener("change", reset);
      cancelAnimationFrame(frame);
      reset();
      root.removeAttribute("data-scrolled");
    };
  }, []);
  useEffect(() => {
    if (searchOpen || !restoreSearchFocus.current) return;
    // Touch does not necessarily focus the trigger. Restore its focus only
    // after the background is no longer inert, never after a search navigation.
    const frame = requestAnimationFrame(() => {
      restoreSearchFocus.current = false;
      const opener = searchOpener.current;
      const target = opener && opener !== document.body && opener.isConnected && opener.getClientRects().length
        ? opener
        : Array.from(document.querySelectorAll<HTMLElement>("[data-search-trigger]")).find((element) => element.getClientRects().length);
      target?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [searchOpen]);
  useEffect(() => {
    const destination = pendingSearchFocus.current;
    if (!destination || searchOpen || destination.pathname !== actualPathname || destination.search !== routeSearch) return;
    const frame = requestAnimationFrame(() => {
      pendingSearchFocus.current = null;
      mainRef.current?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [actualPathname, routeSearch, searchOpen]);
  function closeSearch() {
    restoreSearchFocus.current = true;
    setSearchOpen(false);
  }
  const directory = useQuery({
    queryKey: researchShellKey,
    queryFn: ({ signal }) => api<ResearchShell>("/research/shell", { signal }),
    enabled: searchOpen,
    staleTime: 60_000,
    retry: 0,
  });
  const onIndexPage = pathname === "/research" && params.get("type") === "index";
  const indexCatalog = useIndexCatalog(searchOpen || onIndexPage);
  const online = useBrowserOnline();
  const directoryOffline = !online || directory.fetchStatus === "paused" || indexCatalog.fetchStatus === "paused";
  const researchFailed = directory.isError;
  const indexFailed = indexCatalog.isError;
  const catalogPending = directory.isPending || indexCatalog.isPending;
  const initialCatalogRead = catalogPending ||
    (!directory.data && directory.isFetching) || (!indexCatalog.data && indexCatalog.isFetching);
  const catalogsReady = directory.isSuccess && indexCatalog.isSuccess;
  const directoryIssue = directoryOffline
    ? t("网络已断开。页面搜索仍可使用，研究清单将在重连后更新。", "You’re offline. You can still search pages. The research list will update when you reconnect.")
    : researchFailed ? t("研究清单暂不可用，页面搜索仍可使用。", "Research list unavailable. You can still search pages.")
    : indexFailed ? t("指数查询暂不可用，页面搜索仍可使用。", "Index search unavailable. You can still search pages.") : undefined;
  const [previousDirectoryIssue, setPreviousDirectoryIssue] = useState<string>();
  if (searchOpen && previousDirectoryIssue !== directoryIssue && directoryIssue) setPreviousDirectoryIssue(directoryIssue);
  else if (!searchOpen && previousDirectoryIssue) setPreviousDirectoryIssue(undefined);
  const directoryLoading = t("正在加载研究清单…", "Loading research list…");
  const directoryMessage = directoryIssue ?? (catalogPending
    ? directoryLoading
    : previousDirectoryIssue && catalogsReady ? t("研究清单可用。", "Research list available.") : undefined);
  const listedIndices = useListedIndices();
  const indexName = (id: string) => {
    const index = indexCatalog.data?.find((item) => item.id === id);
    return index ? (locale === "zh" ? index.nameZh : index.name) : undefined;
  };
  const indices: SearchIndex[] = (indexCatalog.data ?? []).map((index) => ({
    id: index.id,
    label: locale === "zh" ? index.nameZh : index.name,
    detail: index.symbol ?? index.compiler ?? undefined,
    aliases: [index.name, index.nameZh, index.symbol ?? "", ...index.aliases].join(" "),
    listed: listedIndices.has(index.id),
  }));
  const findText = query.trim();
  const pages = navigation.map((item) => ({ href: item.href, label: dock ? item.mobileLabel : item.label, aliases: pageAliases[item.href] }));
  const profileId = profile.data?.profileId ?? null;
  const visit = recentVisit(pathname, new URLSearchParams(routeSearch), pages, locale, indexName);
  const visitHref = visit?.href;
  const visitLabel = visit?.label;
  const visitKey = JSON.stringify([visitHref, visitLabel]);
  // Adjust route-derived history before children render, not in an effect that
  // would add another render after every navigation. Nothing leaves this shell.
  if (history.scope !== profileId || history.visit !== visitKey) {
    const items = history.scope === profileId ? history.items : [];
    setHistory({ scope: profileId, visit: visitKey, items: visit ? rememberVisit(items, visit) : items });
  }
  const recent = history.scope === profileId ? history.items.map((item) => {
    const url = new URL(item.href, "https://workspace.invalid");
    return recentVisit(url.pathname, url.searchParams, pages, locale, indexName) ?? item;
  }) : [];
  const currentTicker = pathname === "/research" ? params.get("ticker") : null;
  // The open stock, fund or index names the tab before the page does.
  useDocumentTitle(documentTitle(
    pathname === "/research" ? (onIndexPage ? indexName(params.get("index") ?? "") : params.get("ticker")) : null,
    active?.label,
  ));
  const researchIcon = navigation.find((page) => page.href === "/research")?.icon ?? Search;
  // On Research the address keeps its view, filters and everything else, and gains only the text
  // to find: the page opens its finder over itself and drops the text again, so closing the finder
  // leaves the page as it was. Elsewhere, and from a cited reading, which has no finder, Research
  // opens with the finder.
  const onResearch = pathname === "/research" && !params.has("evidence");
  const findQuery = new URLSearchParams(onResearch ? routeSearch : "");
  findQuery.set("find", findText);
  const results: CommandResult[] = [
    ...searchWorkspace({ query, pages, instruments: directory.data?.instruments ?? [], indices, recent, currentTicker, locale })
      .map((item) => ({ ...item, Icon: navigation.find((page) => page.href === item.href.split("?")[0])?.icon ?? Search })),
    ...(findText
      ? [
          {
            href: "/holdings?q=" + encodeURIComponent(findText),
            label:
              t("在持仓中搜索", "Search holdings") + " “" + findText + "”",
            detail: undefined,
            group: "holdings" as const,
            Icon: ChartPie,
          },
        ]
      : []),
    // A security outside the research list: the research finder searches every listing for it.
    ...(findsSecurity(findText, directory.data?.instruments ?? [])
      ? [
          {
            href: "/research?" + findQuery,
            label: t("在全部证券中查找", "Find in all securities") + " “" + findText + "”",
            detail: undefined,
            group: "securities" as const,
            Icon: researchIcon,
            replace: onResearch,
          },
        ]
      : []),
  ];
  const lensNeedsSecurity = needsSecurity(query, currentTicker);
  const matchCount = results.filter(({ group }) => group !== "holdings" && group !== "securities").length;
  const noResults = findText && matchCount === 0 && catalogsReady && !directory.isFetching &&
    !indexCatalog.isFetching && !directoryOffline && !lensNeedsSecurity
    ? t("没有找到“", "No results for “") + findText + "”"
    : undefined;
  function navigate(item: CommandResult, keyboard: boolean) {
    const route = presentationLink(actualPathname, item.href);
    restoreSearchFocus.current = route.separate;
    setSearchOpen(false);
    if (route.separate) window.open(route.href, "_blank", "noopener");
    // A finder handoff keeps the current address and lets the finder take focus.
    else if (item.replace) window.history.replaceState(null, "", route.href);
    else if (!navigateBuild?.(route.href)) {
      if (keyboard && item.group !== "securities") {
        const destination = new URL(route.href, window.location.href);
        pendingSearchFocus.current = { pathname: destination.pathname, search: destination.searchParams.toString() };
      }
      router.push(route.href);
    }
  }
  function revealPageFocus(event: FocusEvent<HTMLElement>) {
    const target = event.target;
    if (!event.currentTarget.contains(target) || target.tabIndex < 0 || !target.matches(":focus-visible")) return;
    cancelAnimationFrame(focusFrame.current);
    // Scroll padding guides native focus navigation. Correct engines that leave
    // a target behind a bar when it was already technically in the viewport.
    focusFrame.current = requestAnimationFrame(() => {
      if (document.activeElement !== target || !target.getClientRects().length) return;
      const topbar = topbarRef.current;
      const headerBottom = topbar ? Math.max(0, topbar.getBoundingClientRect().bottom) : 0;
      const dockBottom = dockRef.current?.getBoundingClientRect();
      const end = dockBottom?.height ? dockBottom.top : window.innerHeight;
      const box = target.getBoundingClientRect();
      let start = headerBottom;
      const strip = target.closest(".mx-reading-sections")?.parentElement?.querySelector(".mx-section-rail");
      const stripBox = strip?.getBoundingClientRect();
      if (strip && stripBox && getComputedStyle(strip).display === "block" && stripBox.top <= start + 1) {
        start = Math.max(start, stripBox.bottom);
      }
      const gap = 4; // The outline plus its offset.
      if (box.top < start + gap) window.scrollBy({ top: box.top - start - gap, behavior: "instant" });
      else if (box.bottom > end - gap && box.height <= end - start - gap * 2) {
        window.scrollBy({ top: box.bottom - end + gap, behavior: "instant" });
      }
    });
  }

  const systemResolved = osColorScheme === "dark"
    ? t("深色", "Dark")
    : osColorScheme === "light"
      ? t("浅色", "Light")
      : null;
  const appearances = [
    { value: "light", label: t("浅色", "Light"), Icon: Sun },
    { value: "dark", label: t("深色", "Dark"), Icon: Moon },
    {
      value: "auto",
      label: systemResolved ? `${t("跟随系统", "System")} · ${systemResolved}` : t("跟随系统", "System"),
      Icon: Contrast,
    },
  ] as const;
  const appearanceItems = (
    <DropdownMenuRadioGroup
      aria-label={t("外观", "Appearance")}
      value={colorScheme}
      onValueChange={(value) => { if (isColorScheme(value)) setColorScheme(value); }}
    >
      {appearances.map((item) => (
        <DropdownMenuRadioItem key={item.value} value={item.value} className={menuItem} closeOnClick>
          <item.Icon size={18} className="size-[18px]" aria-hidden="true" />
          {item.label}
        </DropdownMenuRadioItem>
      ))}
    </DropdownMenuRadioGroup>
  );
  const nextLocale = locale === "zh"
    ? { value: "en" as const, label: "English", lang: "en", action: "Switch to English" }
    : { value: "zh" as const, label: "中文", lang: "zh-CN", action: "切换到中文" };
  const theme = (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger
        className={buttonVariants({ variant: "ghost", size: "icon", className: topbarPreference + " " + shellFocus })}
        aria-label={t("选择外观", "Choose appearance")}
      >
        <Contrast size={20} aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent portalContainer={popupContainer} align="end" className={"mx-appearance-menu w-[190px] " + menuContent}>{appearanceItems}</DropdownMenuContent>
    </DropdownMenu>
  );
  // Phones reach the six main pages from the dock. This one menu holds only
  // what the dock lacks: workspace management and, on the web, preferences.
  const more = (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger
        className={buttonVariants({ variant: "ghost", size: "icon", className: "mx-topbar-more hidden! dock-viewport:inline-flex! app-chrome:hidden! " + shellFocus })}
        aria-label={t("更多", "More")}
      >
        <Ellipsis size={20} aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent portalContainer={popupContainer} align="end" className={"mx-more-menu w-[220px] [:where(&_[data-slot=dropdown-menu-item][aria-current])]:bg-accent [:where(&_[data-slot=dropdown-menu-item][aria-current])]:text-accent-foreground [:where(&_[data-slot=dropdown-menu-item][aria-current])]:font-semibold " + menuContent}>
        {navigation.filter((n) => n.group === 2).map((n) => (
          <DropdownMenuItem
            key={n.href}
            nativeButton={false}
            render={<Link href={n.href} />}
            aria-current={active?.href === n.href ? "page" : undefined}
            className={"no-underline aria-[current=page]:font-semibold " + menuItem}
          >
            <n.icon size={18} className="size-[18px]" aria-hidden="true" />
            {n.label}
            {active?.href === n.href && <Check className="ml-auto" size={16} aria-hidden="true" />}
          </DropdownMenuItem>
        ))}
        {!desktop && (
          <>
            <DropdownMenuSeparator role="separator" />
            <DropdownMenuItem
              className={menuItem}
              aria-label={nextLocale.action}
              onClick={() => setLocale(nextLocale.value)}
            >
              <Globe size={18} className="size-[18px]" aria-hidden="true" />
              <span lang={nextLocale.lang}>{nextLocale.label}</span>
            </DropdownMenuItem>
            <DropdownMenuSeparator role="separator" />
            {appearanceItems}
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
  const links = (groups: number[]) => (
    <NavigationGroup activeHref={active && groups.includes(active.group) ? active.href : undefined}>
      {navigation.filter((n) => groups.includes(n.group)).map((n) => (
        <NavigationHint key={n.href} label={n.label}>
          <Link
            href={n.href}
            aria-label={n.label}
            aria-current={active?.href === n.href ? "page" : undefined}
            className={railLink}
          >
            <NavigationIcon icon={n.icon} />
          </Link>
        </NavigationHint>
      ))}
    </NavigationGroup>
  );
  const searchTrigger = (className: string, position: "bottom-end" | "right") => (
    <Tip
      label={<><span aria-hidden="true">{t("搜索", "Search")}</span>{os !== "undetermined" && <kbd>{appleKeyboard ? "⌘ K" : "Ctrl K"}</kbd>}</>}
      position={position}
      offset={position === "right" ? 12 : 8}
    >
      <Button
        className={className + " " + shellFocus}
        variant="ghost"
        size="icon"
        data-search-trigger
        aria-label={t("搜索", "Search")}
        aria-haspopup="dialog"
        aria-expanded={searchOpen}
        aria-keyshortcuts={appleKeyboard ? "Meta+K" : "Control+K"}
        onClick={(event) => {
          pendingSearchFocus.current = null;
          searchOpener.current = event.currentTarget;
          restoreSearchFocus.current = false;
          setSearchOpen(true);
        }}
      >
        <Search size={20} aria-hidden="true" />
      </Button>
    </Tip>
  );
  return (
    <div className={desktop ? workspace + " mx-desktop-app app-chrome:[--shell-page-top:20px]" : workspace} data-assistant-open={assistant.open || undefined}>
      <Suspense fallback={null}><SearchRouteObserver onChange={setRouteSearch} /></Suspense>
      <a className={skipLink} href="#main-content" inert={assistantOverlay || undefined}>
        {t("跳到正文", "Skip to content")}
      </a>
      <aside className={sidebar} inert={assistantOverlay || undefined}>
        <Link
          href="/"
          className={buttonVariants({ variant: "ghost", size: "icon", className: "mx-brand self-center [margin-block-end:24px] app-chrome:hidden! " + shellFocus })}
          aria-label={t("Trading Max · 组合总览", "Trading Max · Overview")}
        >
          <BrandMark size={32} className="mx-brand-symbol block shrink-0" />
        </Link>
        {desktop && searchTrigger("mx-sidebar-search hidden! self-center w-[48px]! min-w-[48px]! h-[48px]! p-0! app-chrome:flex! app-chrome:[margin-block:4px_8px] app-chrome:text-sidebar-foreground!", "right")}
        <nav aria-label={t("主导航", "Primary navigation")}>
          {links([0, 1])}
        </nav>
        <div className="mx-sidebar-bottom mt-auto pt-mx-lg">
          {desktop ? <DesktopStatus localWorkspace={localWorkspace} demonstration={demonstration} /> : <nav className="[border-top:1px_solid_var(--sidebar-border)] pt-[12px]" aria-label={t("工作区管理", "Workspace management")}>
            {links([2])}
          </nav>}
        </div>

      </aside>
      <div className="mx-content ms-(--shell-rail-width) desktop:[@media_screen]:[.mx-app[data-assistant-open]_&]:[margin-inline-end:var(--mx-assistant-dock-width)] [padding-block-end:var(--shell-dock-clearance)] print:[margin-inline:0] print:[padding-block-end:0]" inert={assistantOverlay || undefined}>
        <header className={topbar} ref={topbarRef}>
          <div className="mx-topbar-title [min-inline-size:0] flex-[1] text-[0.8125rem]">
            <span className="mx-topbar-workspace hidden">
              {profile.data?.displayName ||
                t("工作区", "Workspace")}
            </span>
            <span className="mx-breadcrumb-divider hidden" aria-hidden="true">/</span>
            <strong className={topbarTitle}>{active?.label}</strong>
          </div>
          <div className="mx-topbar-actions flex items-center gap-[4px] app-chrome:[&>:not(.mx-assistant-trigger,.mx-tag)]:hidden!">
            {demonstration && <Tag>{t("演示数据", "Demo data")}</Tag>}
            <AssistantEntry />
            {searchTrigger("mx-topbar-search", "bottom-end")}
            {/* In the App, language lives in workspace preferences and appearance follows macOS. */}
            {!desktop && <Button
              className={topbarPreference + " " + shellFocus}
              variant="ghost"
              size="icon"
              aria-label={nextLocale.action}
              onClick={() => setLocale(nextLocale.value)}
            >
              <Globe size={20} aria-hidden="true" />
            </Button>}
            {!desktop && theme}
            {more}
          </div>
        </header>
        <main className={main} ref={mainRef} id="main-content" tabIndex={-1} onFocus={revealPageFocus}>
          <OverlayPopupContainer.Provider value={popupContainer}>{children}</OverlayPopupContainer.Provider>
          <div ref={popupContainer} />
        </main>
      </div>
      <AssistantPanel overlay={compactAssistant} page={active?.href.slice(1) || "overview"} scopeLabel={active?.label ?? t("工作区", "Workspace")} searchOpen={searchOpen} />
      <nav inert={assistantOverlay || undefined}
        className={mobileDock}
        ref={dockRef}
        aria-label={t("快捷导航", "Quick navigation")}
      >
        <NavigationGroup dock activeHref={active && active.group < 2 ? active.href : undefined}>
        {navigation
          .filter((n) => n.group < 2)
          .map((n) => (
            <Link
              key={n.href}
              href={n.href}
              className={mobileDockLink}
              aria-current={active?.href === n.href ? "page" : undefined}
            >
              <NavigationIcon icon={n.icon} />
              <span className="min-w-0 max-w-full wrap-anywhere">{n.mobileLabel}</span>
            </Link>
          ))}
        </NavigationGroup>
      </nav>
      <CommandPalette
        open={searchOpen}
        onClose={closeSearch}
        query={query}
        onQueryChange={setQuery}
        results={results}
        onSelect={navigate}
        allowImplicitFallback={!(initialCatalogRead && /^[a-z0-9^][a-z0-9.^=-]*$/i.test(findText.normalize("NFKC")))}
        matchCount={findText && catalogsReady && !directory.isFetching && !indexCatalog.isFetching ? matchCount : undefined}
        searchHint={lensNeedsSecurity ? t("加上代码，例如 ARM 技术面。", "Add a ticker, such as ARM technical.") : undefined}
        noResults={noResults}
        providerMessage={directoryMessage}
        providerNotice={directoryIssue ?? (catalogPending ? directoryLoading : undefined)}
        onRetry={(researchFailed || indexFailed) && !directoryOffline ? () => {
          if (researchFailed) void directory.refetch();
          if (indexFailed) void indexCatalog.refetch();
        } : undefined}
        onClearRecent={!findText && recent.length > 0 ? () => setHistory((previous) => ({ ...previous, items: [] })) : undefined}
      />
    </div>
  );
}
