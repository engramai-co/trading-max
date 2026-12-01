"use client";

import { textLinkClass } from "@/ui/workspace-primitives";
import { Activity, ArrowRight, CircleAlert, CloudCheck, Info, Settings, Upload } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";
import type { HealthDetails } from "@/lib/types";
import { api } from "./data";
import { auxiliaryPage } from "./desktop-routing";
import { activityState } from "./desktop-status";
import { documentTitle, useDocumentTitle } from "./document-title";
import { useCopy } from "./foundation";
import { NavigationHint, railLink, skipLink } from "./navigation-group";
import Link from "./link";
import { useWorkspaceProfile } from "./profile";

export function useActivity(enabled = true) {
  return useQuery({ queryKey: ["workspace-health"], enabled, queryFn: ({ signal }) => api<HealthDetails>("/health/details", { signal }), refetchInterval: 15_000, retry: 1 });
}

export function DesktopStatus({ localWorkspace = false, demonstration = false }: { localWorkspace?: boolean; demonstration?: boolean }) {
  const t = useCopy();
  const query = useActivity(!demonstration);
  const state = activityState(query.data ?? null, localWorkspace);
  const label = demonstration ? t("数据状态", "Data status") : query.isError ? t("同步状态不可用", "Sync status unavailable") : query.isPending ? t("正在检查同步状态", "Checking sync status")
    : state.tone === "degraded" || state.tone === "unavailable" ? t("同步需要检查", "Sync needs attention")
    : state.tone === "setup" ? t("等待首次同步", "Awaiting first sync")
    : state.running ? t("正在同步", "Syncing") : t("数据状态", "Data status");
  const warning = !demonstration && (query.isError || state.tone === "degraded" || state.tone === "unavailable");
  return <nav className="mx-desktop-tools flex flex-col gap-[4px] [border-top:1px_solid_var(--sidebar-border)] pt-[12px]" aria-label={t("工作区管理", "Workspace management")}>
    <NavigationHint label={label}>
      <Link href="/health" aria-label={label} className={railLink + (warning ? " mx-desktop-warning" : "")}>
        {demonstration ? <Info size={20} aria-hidden="true" /> : warning ? <CircleAlert size={20} className="text-warning" aria-hidden="true" /> : state.tone === "setup" ? <Info size={20} aria-hidden="true" /> : state.running ? <Activity size={20} aria-hidden="true" /> : <CloudCheck size={20} aria-hidden="true" />}
      </Link>
    </NavigationHint>
    <NavigationHint label={t("导入记录", "Import records")}><Link href="/imports" className={railLink} aria-label={t("导入记录", "Import records")}><Upload size={20} aria-hidden="true" /></Link></NavigationHint>
    <NavigationHint label={t("工作区设置", "Workspace settings")}><Link href="/settings" className={railLink} aria-label={t("工作区设置", "Workspace settings")}><Settings size={20} aria-hidden="true" /></Link></NavigationHint>
  </nav>;
}

export function DesktopSurface({ children, localWorkspace, demonstration }: { children: ReactNode; localWorkspace: boolean; demonstration: boolean }) {
  const t = useCopy();
  const pathname = usePathname();
  const profile = useWorkspaceProfile();
  const surface = auxiliaryPage(pathname);
  const name = profile.data?.displayName || t("当前工作区", "Current workspace");
  useDocumentTitle(documentTitle(surface === "activity" ? t("数据状态", "Data status")
    : surface === "imports" ? t("导入记录", "Import records") : t("工作区设置", "Workspace settings")));
  return <div className={[
    "mx-desktop-surface min-h-dvh bg-background",
    "mx-desktop-" + surface,
    "[&_.mx-page-heading]:items-start desktop-aux-compact:[&_.mx-page-heading]:flex-col",
    "[&_.mx-page-heading_h1]:text-[27px] phone-viewport:[&_.mx-page-heading_h1:not(.sr-only)]:text-(length:--mx-text-page)",
    "[&_.mx-page-heading_p]:max-w-[590px] [&_.mx-page]:gap-[22px]",
    "[&_.mx-panel]:p-[22px] phone-viewport:[&_.mx-page_.mx-panel:not(.mx-bento,.mx-overview-portfolio)]:p-(--mx-space-panel)",
    "[&_.mx-panel-title_h2]:text-[16px]",
  ].join(" ")}>
    <a className={skipLink} href="#main-content">{t("跳到正文", "Skip to content")}</a>
    <header className="mx-desktop-source sticky top-0 z-100 flex min-h-[66px] items-center justify-between gap-5 border-b border-b-border bg-background px-[34px] py-3.5 desktop-aux-compact:px-[18px]">
      <div className="flex min-w-0 items-baseline gap-3 desktop-aux-compact:flex-col desktop-aux-compact:gap-1">
        <strong className="truncate text-[13px] font-semibold">{name}</strong>
        <span className="shrink-0 text-[12px] text-muted-foreground">{demonstration ? t("演示数据 · 只读", "Demo data · Read-only") : localWorkspace ? t("本地工作区", "Local workspace") : t("当前服务", "Current service")}</span>
      </div>
      <Link href="/" className={textLinkClass + " flex items-center gap-[7px] text-[12px] whitespace-nowrap"}>{t("回到工作区", "Back to workspace")}<ArrowRight aria-hidden="true" size={16} /></Link>
    </header>
    <main id="main-content" tabIndex={-1} className="mx-auto my-0 max-w-[1060px] px-mx-xl pt-[30px] pb-12 desktop-aux-compact:px-[18px] desktop-aux-compact:py-mx-lg">{children}</main>
  </div>;
}
