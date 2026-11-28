import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { BREAKPOINTS, MEDIA_QUERIES } from "./breakpoints";

const themeCssPath = resolve(__dirname, "../app/shadcn-theme.css");

function parseLengthDeclarations(css: string, unit: "px" | "em"): Record<string, number> {
  const result: Record<string, number> = {};
  const pattern = new RegExp(`(--[a-z0-9-]+)\\s*:\\s*(\\d+)${unit}\\s*;`, "gi");
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(css)) !== null) {
    result[match[1]] = Number(match[2]);
  }
  return result;
}

describe("breakpoints single source of truth", () => {
  it("matches every @theme breakpoint and viewport threshold in app/shadcn-theme.css", () => {
    const css = readFileSync(themeCssPath, "utf8");
    const pxVars = parseLengthDeclarations(css, "px");
    const emVars = parseLengthDeclarations(css, "em");

    expect(pxVars["--breakpoint-narrow"]).toBe(BREAKPOINTS.narrowMax);
    expect(pxVars["--breakpoint-phone"]).toBe(BREAKPOINTS.phoneMax + 1);
    expect(pxVars["--breakpoint-tablet"]).toBe(BREAKPOINTS.tabletMax + 1);
    expect(pxVars["--breakpoint-wide-map"]).toBe(BREAKPOINTS.wideMapMin);
    expect(pxVars["--breakpoint-desktop"]).toBe(BREAKPOINTS.desktopMax + 1);
    expect(pxVars["--breakpoint-wide"]).toBe(BREAKPOINTS.wideMin);

    expect(pxVars["--mx-bp-narrow-max"]).toBe(BREAKPOINTS.narrowMax);
    expect(pxVars["--mx-bp-phone-max"]).toBe(BREAKPOINTS.phoneMax);
    expect(pxVars["--mx-bp-tablet-max"]).toBe(BREAKPOINTS.tabletMax);
    expect(pxVars["--mx-bp-phone-landscape-max-height"]).toBe(BREAKPOINTS.phoneLandscapeMaxHeight);
    expect(pxVars["--mx-bp-wide-map-min"]).toBe(BREAKPOINTS.wideMapMin);
    expect(pxVars["--mx-bp-desktop-max"]).toBe(BREAKPOINTS.desktopMax);
    expect(pxVars["--mx-bp-wide-min"]).toBe(BREAKPOINTS.wideMin);
    expect(emVars["--mx-bp-research-index-max"]).toBe(BREAKPOINTS.researchIndexMaxEm);
  });

  it("derives named media queries from the consolidated pixel and em thresholds", () => {
    expect(MEDIA_QUERIES.narrow).toBe("(max-width: 375px)");
    expect(MEDIA_QUERIES.phone).toBe("(max-width: 767px)");
    expect(MEDIA_QUERIES.researchIndexPhone).toBe("(max-width: 48em)");
    expect(MEDIA_QUERIES.desktop).toBe("(min-width: 768px)");
    expect(MEDIA_QUERIES.phoneDock).toBe(
      "(max-width: 767px), (max-width: 959px) and (max-height: 500px) and (pointer: coarse)",
    );
    expect(MEDIA_QUERIES.shortLandscapeDock).toBe(
      "(max-width: 959px) and (max-height: 500px) and (orientation: landscape) and (pointer: coarse)",
    );
    expect(MEDIA_QUERIES.touchLayout).toBe(
      "(max-width: 767px), (hover: none) and (pointer: coarse)",
    );
    expect(MEDIA_QUERIES.wideMap).toBe("(min-width: 1180px)");
    expect(MEDIA_QUERIES.compactDesktop).toBe("(max-width: 1199px)");
    expect(MEDIA_QUERIES.wide).toBe("(min-width: 1280px)");
  });

  it("stays aligned with the matching shell, assistant, global-markets, and research-index CSS media queries", () => {
    const shellCss = readFileSync(resolve(__dirname, "../app/styles/23-workspace-shell.css"), "utf8");
    const assistantCss = readFileSync(resolve(__dirname, "../app/styles/19-assistant.css"), "utf8");
    const globalMarkets = readFileSync(resolve(__dirname, "../workspace/global-markets.tsx"), "utf8");
    const researchIndex = readFileSync(resolve(__dirname, "../workspace/research-index.tsx"), "utf8");
    const researchIndexChartTsx = readFileSync(resolve(__dirname, "../workspace/research-index-chart.tsx"), "utf8");

    expect(shellCss).toContain(`@media ${MEDIA_QUERIES.phoneDock}`);
    expect(shellCss).toContain(`@media ${MEDIA_QUERIES.shortLandscapeDock}`);
    expect(shellCss).toContain(`@media ${MEDIA_QUERIES.compactDesktop}`);
    expect(shellCss).toContain(`@media ${MEDIA_QUERIES.phone}`);
    expect(assistantCss).toContain(`@media ${MEDIA_QUERIES.phoneDock}`);
    expect(assistantCss).toContain(`@media ${MEDIA_QUERIES.compactDesktop}`);
    expect(globalMarkets).toContain("phone-viewport:");
    expect(globalMarkets).toContain("phone-viewport:pointer-coarse:");
    expect(globalMarkets).toContain("@min-[1052px]/world-markets:");
    const indexMediaVariant = `[@media(max-width:${BREAKPOINTS.researchIndexMaxEm}em)]`;
    expect(researchIndex).toContain(indexMediaVariant);
    expect(researchIndexChartTsx).toContain(indexMediaVariant);
    expect(researchIndexChartTsx).toContain('useBreakpoint("researchIndexPhone")');
  });

  it("defines one shared Tailwind variant for each viewport query", () => {
    const css = readFileSync(themeCssPath, "utf8");
    const lengths: Record<string, string> = {};
    for (const [token, value] of Object.entries(parseLengthDeclarations(css, "px"))) lengths[token] = `${value}px`;
    for (const [token, value] of Object.entries(parseLengthDeclarations(css, "em"))) lengths[token] = `${value}em`;
    // Each shared variant is defined once, so a later copy cannot silently override it.
    const definition = (name: string) => {
      const definitions = css.split(new RegExp(`@custom-variant ${name}[ ({]`, "u")).slice(1);
      expect(definitions, name).toHaveLength(1);
      return definitions[0];
    };
    const variantQuery = (name: string) => definition(name)
      .match(/@media ([^{]+) \{/u)?.[1]
      .replace(/\s+/gu, " ")
      .replace(/--theme\((--mx-bp-[a-z-]+)\)/gu, (_, token: string) => lengths[token]);

    expect(variantQuery("narrow-viewport")).toBe(MEDIA_QUERIES.narrow);
    expect(variantQuery("phone-viewport")).toBe(MEDIA_QUERIES.phone);
    expect(variantQuery("tablet-viewport")).toBe(`(max-width: ${BREAKPOINTS.tabletMax}px)`);
    expect(variantQuery("compact-viewport")).toBe(MEDIA_QUERIES.compactDesktop);
    expect(variantQuery("dock-viewport")).toBe(MEDIA_QUERIES.phoneDock);
    expect(variantQuery("landscape-dock")).toBe(MEDIA_QUERIES.shortLandscapeDock);
    expect(variantQuery("research-index-phone")).toBe(MEDIA_QUERIES.researchIndexPhone);
    expect(definition("narrow-english-dock"))
      .toMatch(/^\{\s*@media \(max-width: 359px\) \{\s*&:where\(html\[lang\^="en"\] \*\) \{\s*@slot;/u);
    expect(definition("app-chrome")).toMatch(
      /^\(&:where\(html\[data-desktop-chrome="overlay"\] \.mx-desktop-app, html\[data-desktop-chrome="overlay"\] \.mx-desktop-app \*\)\);/u,
    );
  });
});
