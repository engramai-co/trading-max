"use client";

import { panelClass } from "@/ui/workspace-primitives";
import { useLocale } from "@/components/locale-provider";
import { Skeleton } from "@/components/ui/skeleton";
import { LoadingStatus, useCopy } from "./foundation";
import { settingsFormGridClass } from "./settings-styles";

type SettingsSection = "accounts" | "models" | "assistant" | "connected-ai" | "automation" | "preferences";

export function SettingsLoading({ section, onboarding = false }: {
  section: SettingsSection | "cfd" | "local-onboarding" | "updates";
  onboarding?: boolean;
}) {
  const t = useCopy();
  const label = section === "local-onboarding"
    ? t("正在读取本地工作区状态…", "Loading local workspace status…")
    : t("正在读取数据…", "Loading data…");
  const chinese = useLocale().locale === "zh";

  function panel(height: string, children: React.ReactNode) {
    return (
      <Skeleton className={`${panelClass} ${height}`}>
        <div className="mb-6 h-3 w-36 max-w-full rounded-full bg-muted max-[767px]:mb-4" />
        {children}
      </Skeleton>
    );
  }

  const heading = <div className="h-3 w-28 max-w-full rounded-full bg-secondary" />;
  const control = <div className="h-10 w-32 max-w-full rounded-full bg-muted pointer-coarse:h-11" />;
  const row = <div className="flex min-w-0 items-center justify-between gap-4">{heading}{control}</div>;
  const connection = (
    <div className="flex min-w-0 flex-col items-start gap-4 rounded-xl border border-border bg-background p-5 max-[767px]:rounded-none max-[767px]:border-0 max-[767px]:bg-transparent max-[767px]:px-0 max-[767px]:py-3">
      {heading}<div className="h-2.5 w-44 max-w-full rounded-full bg-muted" />{control}
    </div>
  );
  const field = <div className="flex min-w-0 flex-col gap-2">{heading}<div className="h-10 w-full rounded-full bg-muted pointer-coarse:h-11" /></div>;

  const cfdPanel = () => panel("min-h-[460px] max-[767px]:min-h-[569px]", (
    <div className="mt-8 grid gap-8">{control}{row}{field}</div>
  ));
  const updatesPanels = () => (
    <div className="flex flex-col gap-5 phone-viewport:gap-(--mx-space-section)">
      <div className="grid grid-cols-2 gap-5 tablet-viewport:grid-cols-[minmax(0,1fr)] phone-viewport:gap-(--mx-space-section)">
        {panel("min-h-[220px] max-[767px]:min-h-[228px]", <div className="grid gap-4">{field}{control}</div>)}
        {panel("min-h-[465px] max-[767px]:min-h-[465px]", <div className="grid gap-3">{row}{row}{row}</div>)}
      </div>
      {panel("min-h-[280px] max-[767px]:min-h-[248px]", <div className="grid gap-4">{row}{row}</div>)}
    </div>
  );

  return (
    <div className="relative flex min-w-0 flex-col gap-[22px] max-[767px]:gap-6" data-settings-loading={section}>
      <LoadingStatus label={label} />
      {section === "accounts" && <>
        {panel("min-h-[265px] max-[767px]:min-h-[333px]", (
          <div className="grid grid-cols-2 gap-[18px] max-[767px]:grid-cols-1 max-[767px]:gap-0">{connection}{connection}</div>
        ))}
        {!onboarding && <>
          {updatesPanels()}
          {panel(`min-h-[156px] ${chinese ? "max-[767px]:min-h-[133px]" : "max-[767px]:min-h-[136px]"}`, row)}
          {panel("min-h-[220px] max-[767px]:min-h-[206px]", row)}
          {panel("min-h-[202px] max-[767px]:min-h-[181px]", row)}
          {cfdPanel()}
        </>}
      </>}
      {section === "updates" && updatesPanels()}
      {section === "local-onboarding" &&
        panel(chinese ? "min-h-[355px] max-[767px]:min-h-[393px]" : "min-h-[355px] max-[767px]:min-h-[461px]", (
          <div className="flex flex-col gap-mx-lg">
            <div className="flex flex-col gap-2">{heading}<div className="h-2.5 w-44 rounded-full bg-muted" /></div>
            <div className="flex flex-wrap gap-4">{heading}{heading}{heading}</div>
            <div className="rounded-xl bg-muted p-4">{heading}</div>
            {control}
            <div className="h-2.5 w-full rounded-full bg-muted" />
          </div>
        ))}
      {section === "cfd" && cfdPanel()}
      {section === "models" && <>
        {panel(chinese
          ? "min-h-[314px] max-[767px]:min-h-[609px]"
          : "min-h-[314px] max-[767px]:min-h-[667px]", (
          <div className="grid grid-cols-3 gap-[18px] max-[767px]:grid-cols-1 max-[767px]:gap-12">{connection}{connection}{connection}</div>
        ))}
        {panel(chinese
          ? "min-h-[479px] max-[767px]:min-h-[568px]"
          : "min-h-[479px] max-[767px]:min-h-[587px]", (
          <div className="mt-12 grid gap-8">
            {field}{heading}
            <div className={settingsFormGridClass}>{field}{field}</div>
            {control}
          </div>
        ))}
      </>}
      {section === "assistant" &&
        panel(chinese ? "min-h-[436px] max-[767px]:min-h-[338px]" : "min-h-[436px] max-[767px]:min-h-[398px]", <div className="grid gap-4 max-[767px]:gap-3">{row}{row}{row}{row}{control}</div>)}
      {section === "connected-ai" && panel("min-h-40", row)}
      {section === "automation" && <>
        {panel("min-h-[327px] max-[767px]:min-h-[253px]", <div className="grid gap-4">{row}{row}{row}{heading}</div>)}
        {panel(chinese ? "min-h-[161px] max-[767px]:min-h-[115px]" : "min-h-[161px] max-[767px]:min-h-[137px]", row)}
      </>}
      {section === "preferences" &&
        panel("min-h-[571px] max-[767px]:min-h-[826px]", (
          <div className="mt-10 grid grid-cols-2 gap-5 max-[767px]:grid-cols-1">
            {field}{field}{field}{field}{field}{field}{field}
          </div>
        ))}
    </div>
  );
}
