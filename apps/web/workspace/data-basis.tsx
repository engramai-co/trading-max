"use client";

import type { ReactNode } from "react";
import { useLocale } from "@/components/locale-provider";

export function DataBasis({ children }: { children: ReactNode }) {
  const { locale } = useLocale();
  return <p className="mx-help-basis [&_strong]:font-semibold"><strong>{locale === "zh" ? "数据口径" : "Data basis"}</strong>{" "}{children}</p>;
}
