"use client";

import { lazy, Suspense, type ReactNode } from "react";
import { Pending } from "./foundation";

const LocalOnboardingPanel = lazy(() => import("./local-onboarding-panel"));

export function LocalOnboarding({ pending = <Pending />, showAccountLink }: {
  pending?: ReactNode;
  showAccountLink?: boolean;
}) {
  return <Suspense fallback={pending}>
    <LocalOnboardingPanel pending={pending} showAccountLink={showAccountLink} />
  </Suspense>;
}
