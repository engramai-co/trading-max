import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement as el } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { compile } from "tailwindcss";
import { expect, it, vi } from "vitest";
import { LocaleProvider } from "@/components/locale-provider";
import { HoldingsPicker } from "./holdings-picker";

it("switches holdings trigger colours with the composer in both motion modes", async () => {
  const picker = el(HoldingsPicker, { disabled: false, onSelect: vi.fn() });
  const html = renderToStaticMarkup(
    el(QueryClientProvider, { client: new QueryClient() }, el(LocaleProvider, { children: picker })),
  );
  const classes = html.match(/<button[^>]* class="([^"]+)"/)?.[1].split(" ") ?? [];
  expect(classes).toEqual(expect.arrayContaining(["mx-assistant-holdings", "text-foreground", "bg-transparent"]));
  const compiler = await compile("@tailwind utilities;");
  const css = compiler.build(classes);
  expect(css).toContain("transition-property: scale;");
  expect(css).toContain("transition-property: opacity;");
  expect(css).not.toMatch(/transition-property:[^;]*(?:color|all)/);
});
