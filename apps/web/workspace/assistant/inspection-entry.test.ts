import { createElement as el, lazy, Suspense, type ComponentType } from "react";
import { renderToString } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/dynamic", () => ({
  default: (loader: () => Promise<ComponentType<Record<string, unknown>>>) => {
    const Lazy = lazy(() => loader().then(component => ({ default: component })));
    return function DynamicWithoutOwnBoundary(props: Record<string, unknown>) {
      return el(Lazy, props);
    };
  },
}));

vi.mock("./inspection", () => {
  return new Promise(() => {});
});

vi.mock("./context", () => ({
  useOptionalAssistant: () => ({ ready: true }),
}));

describe("PageInspection Suspense isolation", () => {
  it("isolates deferred inspection chunk suspension so ready siblings commit immediately", async () => {
    const { PageInspection } = await import("./inspection-entry");

    const html = renderToString(
      el(
        Suspense,
        { fallback: el("div", null, "PARENT_SUSPENDED") },
        el("h2", { "data-citation-ready": "true" }, "Return comparison"),
        el(PageInspection, { role: "attribution", object: "2026-01-01 – 2026-01-30" }),
      ),
    );

    expect(html).toContain("Return comparison");
    expect(html).not.toContain("PARENT_SUSPENDED");
  });
});
