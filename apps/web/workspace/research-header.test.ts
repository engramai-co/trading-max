import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { LocaleProvider } from "@/components/locale-provider";
import { SecurityHeader } from "./research-header";

it.each([0, 123.45])("shows direct holdings of £%s without indirect exposure", (directValueGbp) => {
  const selected = { name: "Synthetic", exchange: "LSE", held: true, directValueGbp, exposureGbp: 456.78 };
  const header = createElement(SecurityHeader, {
    ticker: "SYN", selected, quote: undefined, quotePending: false, listOpen: false, onSwitch: () => {},
  });
  const html = renderToStaticMarkup(createElement(LocaleProvider, null, header));
  expect(html).toContain("£" + directValueGbp.toFixed(2));
  expect(html).not.toContain("£456.78");
});
