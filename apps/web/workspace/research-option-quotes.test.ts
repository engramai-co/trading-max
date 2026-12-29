import { createElement as el, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { LocaleProvider } from "@/components/locale-provider";
import type { ResearchLensSnapshot } from "@/lib/types";
import { OptionsView } from "./research-options";

const expiry = "2026-12-18";
const greeks = { delta: 0.503617, gamma: 0.66003852, gex1pct: 1000 };
const contract = { expiry, side: "call", strike: 100, impliedVolatility: 0.2 };

vi.mock("./route-state", () => ({ useRouteState: () => ({ params: new URLSearchParams() }) }));
vi.mock("@/lib/hooks", async (original) => ({
  ...await original<typeof import("@/lib/hooks")>(),
  useLocalStorage: () => [["bid", "delta", "gamma"], vi.fn(), vi.fn()],
}));
vi.mock("./overlay", async (original) => ({
  ...await original<typeof import("./overlay")>(),
  WorkspaceSheet: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("react", async (original) => {
  const react = await original<typeof import("react")>();
  return {
    ...react,
    useState: (initial: unknown) => react.useState(initial === null ? contract : initial),
  };
});

it.each([
  [0, 0, greeks, "—", "—", "— / —"],
  [1, 0, greeks, "0.5", "0.66004", "0.5036 / 0.660039"],
  [0, 1, greeks, "0.5", "0.66004", "0.5036 / 0.660039"],
  [1, 2, { delta: null, gamma: null, gex1pct: null }, "—", "—", "— / —"],
] as const)("shows quoted Greeks for bid %s, ask %s", (bid, ask, values, delta, gamma, detail) => {
  Object.assign(contract, values, { bid, ask });
  const data = { options: {
    currency: "USD", spot: 100, availability: { currentExpiries: [expiry] },
    expiries: [{ expiry }], contracts: [contract],
  } } as ResearchLensSnapshot;
  const html = renderToStaticMarkup(el(LocaleProvider, null, el(OptionsView, { data })));
  const row = html.match(/<tbody.*?<\/tbody>/)?.[0]?.replace(/<[^>]+>/g, " ").trim().replace(/\s+/g, " ");
  expect(row?.split(" ").slice(0, 2)).toEqual([gamma, delta]);
  if (!bid && !ask) {
    expect(html).toContain("<dt>Gamma / 1%</dt><dd>—</dd>");
    expect(html).toContain("<dt>报价质量</dt><dd>无报价</dd>");
  } else if (values.delta === null) {
    expect(html).toContain("<dt>报价质量</dt><dd>有效双边报价</dd>");
  }
  expect(html.match(/<dt>Delta \/ Gamma<\/dt><dd>(.*?)<\/dd>/)?.[1]).toBe(detail);
});
