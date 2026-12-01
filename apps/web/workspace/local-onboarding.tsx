"use client";

import { Component, lazy, Suspense, useState, type ReactNode } from "react";
import { Pending, QueryError, StatusMessage, useCopy } from "./foundation";

const loadPanel = () => import("./local-onboarding-panel");

class SetupBoundary extends Component<{ children: ReactNode; fallback: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

export function LocalOnboarding({ pending = <Pending />, showAccountLink }: {
  pending?: ReactNode;
  showAccountLink?: boolean;
}) {
  const t = useCopy();
  const [{ Panel, attempt }, setLoad] = useState(() => ({ Panel: lazy(loadPanel), attempt: 0 }));
  const failure = t("未能加载本地工作区设置。", "Local workspace setup could not be loaded.");
  return <SetupBoundary key={attempt} fallback={<div id="local-onboarding">
    <StatusMessage message={failure} />
    <QueryError title={failure} showDataStatusLink={false}
      retry={() => setLoad(previous => ({ Panel: lazy(loadPanel), attempt: previous.attempt + 1 }))} />
  </div>}>
    <Suspense fallback={pending}>
      <Panel pending={pending} showAccountLink={showAccountLink} />
    </Suspense>
  </SetupBoundary>;
}
