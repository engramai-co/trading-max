import assert from "node:assert/strict";
import { test } from "node:test";
import ts from "typescript";

import {
  countCssPxSpacing,
  countTailwindPxSpacing,
  findForbiddenStylesheetImports,
  findForbiddenUiImports,
  findPortfolioViolations,
  findPxSpacingViolations,
  findWorkspaceViolations,
  validateGlobalsManifest,
} from "./check-frontend-architecture.mjs";

const calculation = "lib/portfolio/calculate.ts";

test("keeps shared runtime imports independent of workspace code", () => {
  const check = (path, source) => findWorkspaceViolations(path, ts.createSourceFile(path, source, ts.ScriptTarget.Latest));
  for (const [path, source] of [
    ["lib/dashboard-lenses.ts", 'import { api } from "@/workspace/data";'],
    ["components/ui/numeric-input.tsx", 'import { isImeComposing } from "../../workspace/shortcut-platform";'],
    ["lib/nested/helper.ts", 'export * from "../../workspace/data";'],
    ["components/ui/text-link.tsx", 'const load = () => import("@/" + "workspace/data" as const);'],
    ["lib/helper.ts", 'const load = () => (require as NodeRequire)("../workspace/link");'],
  ]) {
    assert.match(check(path, source).join("\n"), /Workspace dependency/, source);
  }
  assert.match(check("lib/helper.ts", 'import(`@/workspace/${name}`)')[0], /Unresolved/);
  assert.deepEqual(check("lib/helper.ts", 'import type { Json } from "@/workspace/data"; import("./ime");'), []);
  assert.deepEqual(check("components/ui/text-link.tsx", 'import Link from "@/workspace/link";'), []);
  assert.deepEqual(check("workspace/dashboard-lenses.ts", 'import { api } from "./data";'), []);
});

test("follows dynamic portfolio dependencies through shared re-exports to transport code", () => {
  for (const request of [
    'fetch("/synthetic")', 'globalThis.fetch("/synthetic")', 'new WebSocket(url)', 'window["fetch"]("/synthetic")',
    'globalThis.fetch.bind(globalThis)', 'fetch.call(globalThis, url)', 'fetch.apply(globalThis, [url])',
    '(fetch as typeof fetch)(url)',
  ]) {
    const sources = new Map([
      [calculation, 'export async function load() { return import("@/lib/" + "bridge"); }'],
      ["lib/bridge.ts", 'export * from "./transport";'],
      ["lib/transport.ts", `export const request = () => ${request};`],
    ]);
    assert.deepEqual(findPortfolioViolations(sources), ["Transport in pure portfolio dependency: lib/transport.ts"], request);
  }
});

test("rejects a static import of an aliased transport even when exported from lib", () => {
  assert.deepEqual(findPortfolioViolations(new Map([
    [calculation, 'import { request } from "../transport";'],
    ["lib/transport.ts", "export const request = globalThis.fetch;"],
  ])), ["Transport in pure portfolio dependency: lib/transport.ts"]);
});

test("rejects dynamic UI, external and unknown portfolio dependencies inside functions", () => {
  for (const [expression, reason] of [
    ['import("@/workspace/data")', "outside shared lib"],
    ['require("node:https")', "External runtime import"],
    ['import(`../${name}`)', "Unresolved portfolio runtime dependency"],
  ]) {
    const sources = new Map([[calculation, `const load = () => ${expression};`]]);
    assert.match(findPortfolioViolations(sources).join("\n"), new RegExp(reason));
  }
});

test("allows pure portfolio cycles and type-only dependencies", () => {
  const sources = new Map([
    [calculation, [
      'import type { State } from "@/workspace/data";',
      'export { type Request } from "../transport";',
      'type Result = typeof import("external");',
      'export const load = () => import("../pure" as const);',
      'export const maximum = (values: number[]) => Math.max.apply(null, values);',
    ].join("\n")],
    ["lib/pure/index.ts", 'export * from "../portfolio/calculate";'],
  ]);
  assert.deepEqual(findPortfolioViolations(sources), []);
});

test("forbids static, type-only, re-exported, dynamic and CommonJS UI imports", () => {
  const cases = [
    ['import { Button as Control } from "@mantine/core";', "@mantine/core"],
    ['import "@mantine/core/styles.layer.css";', "@mantine/core/styles.layer.css"],
    ['import type { Icon } from "@phosphor-icons/react";', "@phosphor-icons/react"],
    ['export { Modal as Dialog } from "@mantine/core";', "@mantine/core"],
    ['export * from "@phosphor-icons/web";', "@phosphor-icons/web"],
    ['import(`@mantine/notifications`);', "@mantine/notifications"],
    ['import("@mantine/core" as const);', "@mantine/core"],
    ['type Mod = typeof import("@mantine/notifications");', "@mantine/notifications"],
    ['require("@mantine/core");', "@mantine/core"],
    ['require(`@phosphor-icons/react/dist/ssr`);', "@phosphor-icons/react/dist/ssr"],
    ['import Core = require("@mantine/core");', "@mantine/core"],
    ['import(`@mantine/${packageName}`);', "@mantine/"],
    ['require(`@phosphor-icons/${packageName}`);', "@phosphor-icons/"],
    ['import(`@phosphor-icons/react${subpath}`);', "@phosphor-icons/react"],
    ['import((`@mantine/core/${subpath}`));', "@mantine/core/"],
    ['import(String.raw`@mantine/hooks/${subpath}`);', "@mantine/hooks/"],
    ['import(`@phosphor-icons${suffix}/react`);', "@phosphor-icons"],
    ['import("@mantine/" + name);', "@mantine/"],
    ['require("@phosphor-icons/" + "react");', "@phosphor-icons/react"],
    ['import(("@mantine/" + scope) + `/${entry}`);', "@mantine/"],
    ['require("@phosphor-icons" + suffix + "/react");', "@phosphor-icons"],
    ['import { Command } from "cmdk";', "cmdk"],
    ['import { Dialog } from "radix-ui";', "radix-ui"],
    ['import { Root } from "@radix-ui/react-dialog";', "@radix-ui/react-dialog"],
  ];
  for (const [source, specifier] of cases) {
    assert.deepEqual(findForbiddenUiImports("sample.cts", source), [specifier], source);
  }
});

test("allows other packages and references in comments and ordinary strings", () => {
  const source = [
    'import { ArrowRight } from "lucide-react";',
    '// import "@mantine/core";',
    'const warning = "@phosphor-icons/react";',
    'require(`@mantine${"x"}/core`);',
    'require(`@mantine${suffix}-compatible/core`);',
    'require(`@mantine-compatible/${packageName}`);',
    'require("@mantine" + "x/core");',
    'import(base + "/@mantine/core");',
  ].join("\n");
  assert.deepEqual(findForbiddenUiImports("sample.ts", source), []);
});

test("forbids vendor stylesheet imports across CSS import syntax", () => {
  const source = [
    '@import "@mantine/core/styles.layer.css";',
    "@import url('@phosphor-icons/web/bold.css') layer(theme);",
    '@import/**/url(@phosphor-icons/web/fill.css);',
    '@import"@mantine/core/styles.css";',
    "@IMPORT url( '@mantine/hooks/styles.css' ) layer(theme);",
    '/* @import "@mantine/hooks/test.css"; */',
    '@import "./styles/01-foundation.css";',
  ].join("\n");
  assert.deepEqual(findForbiddenStylesheetImports(source), [
    "@mantine/core/styles.css", "@mantine/core/styles.layer.css", "@mantine/hooks/styles.css",
    "@phosphor-icons/web/bold.css", "@phosphor-icons/web/fill.css",
  ]);
});

test("allows stylesheet strings that mention vendor imports", () => {
  const source = [
    '.example::before { content: "@import \'@mantine/core/styles.css\'"; }',
    ".example::after { content: '@import url(@phosphor-icons/web/bold.css)'; }",
    '.escaped\\@import { color: red; }',
    '@importer "@mantine/core/styles.css";',
  ].join("\n");
  assert.deepEqual(findForbiddenStylesheetImports(source), []);
});

test("validateGlobalsManifest enforces layer order, production sources, and optional theme aliases", () => {
  const valid = [
    "@layer theme, base, surfaces, components, utilities;",
    '@import "tailwindcss/theme.css" layer(theme);',
    '@import "tailwindcss/preflight.css" layer(base);',
    '@import "tailwindcss/utilities.css" layer(utilities) source(none);',
    '@import "tw-animate-css";',
    '@import "shadcn/tailwind.css";',
    '@import "./styles/01-foundation.css" layer(surfaces);',
    '@source "../{app,components,lib,ui,workspace}/**/*.{js,jsx,ts,tsx,mjs,cjs,mts,cts}";',
    '@source not "../**/*.{test,spec}.*";',
    '@source not "../**/{tests,__tests__,__mocks__}/**";',
    '@custom-variant dark (&:where([data-tm-color-scheme="dark"], [data-tm-color-scheme="dark"] *));',
  ].join("\n");

  assert.deepEqual(validateGlobalsManifest(valid, ["app/styles/01-foundation.css"]), []);
  assert.ok(validateGlobalsManifest(valid.replace(" source(none)", ""), ["app/styles/01-foundation.css"]).length);
  assert.ok(validateGlobalsManifest(valid, ["app/styles/01-foundation.css"], true).length);
  const withTheme = valid.replace(
    '@import "shadcn/tailwind.css";',
    '@import "shadcn/tailwind.css";\n@import "./shadcn-theme.css";',
  );
  assert.deepEqual(validateGlobalsManifest(withTheme, ["app/styles/01-foundation.css"], true), []);

  const preflight = '@import "tailwindcss/preflight.css" layer(base);';
  for (const replacement of ["", preflight.replace("layer(base)", "layer(surfaces)")]) {
    const invalid = valid.replace(preflight, replacement);
    assert.ok(validateGlobalsManifest(invalid, ["app/styles/01-foundation.css"]).some((m) => /Tailwind and shadcn/.test(m)));
  }
  const commented = valid.replace(preflight, `/* Base reset */ ${preflight} /* Keep the utilities below it. */`);
  assert.deepEqual(validateGlobalsManifest(commented, ["app/styles/01-foundation.css"]), []);
  const misplaced = '/* Extra reset */ @import "tailwindcss/preflight.css" layer(utilities);';
  const duplicate = valid.replace(preflight, `${preflight}\n${misplaced}`);
  assert.ok(validateGlobalsManifest(duplicate, ["app/styles/01-foundation.css"]).length);
  assert.ok(validateGlobalsManifest(valid.replace(preflight, misplaced), ["app/styles/01-foundation.css"]).length);

  const wrongLayerOrder = valid.replace(
    "@layer theme, base, surfaces, components, utilities;",
    "@layer theme, base, components, utilities, surfaces;",
  );
  assert.ok(validateGlobalsManifest(wrongLayerOrder, ["app/styles/01-foundation.css"]).some((m) => /must start with/i.test(m)));
});


test("counts fixed pixel spacing in JSX, variants, cva, and style constants", async () => {
  const source = [
    'const styles = "px-[13px] [margin-block:4px_8px] -mt-[.5px]";',
    'const variants = cva("p-4", { variants: { dense: { true: "[&:hover]:md:gap-x-[6px]! pbs-[2px] space-y-[3px]" } } });',
    'const card = <div className="!inset-x-[3px] pl-[max(6px,var(--base,4px))] lg:bottom-[12px]" />;',
    'const group = <div className={`pt-[2px] ${styles} [@media(max-width:700px)]:right-[-2px]`} />;',
  ].join("\n");

  assert.equal(await countTailwindPxSpacing("sample.tsx", source), 12);
});

test("counts Tailwind's decoded math and ignores custom property fallbacks", async () => {
  const cases = [
    ["p-[calc(12px-1rem)]", 1],
    ["p-[max(var(--x),_var(--y,2px))]", 0],
    ["gap-[clamp(8px,var(--layout_gap,3px),calc(12px-1rem))]", 2],
    ["[padding:calc(12px-1rem)_max(var(--x),_var(--y,2px))]", 1],
  ];
  for (const [utility, expected] of cases) {
    assert.equal(await countTailwindPxSpacing("sample.ts", `const spacing = "${utility}";`), expected, utility);
  }
});

test("counts explicit offsets next to Tailwind spacing lookups", async () => {
  const cases = [
    ["px-[calc(--spacing(4)+2px)]", 1],
    ["px-[calc(theme(spacing.mx-sm)+2px)]", 1],
    ["px-[--spacing(4)]", 0],
    ["px-[theme(spacing.mx-sm)]", 0],
  ];
  for (const [utility, expected] of cases) {
    assert.equal(await countTailwindPxSpacing("sample.ts", `const spacing = "${utility}";`), expected, utility);
  }
});

test("counts exponent-form pixel lengths in Tailwind and CSS", async () => {
  const source = 'const spacing = "p-[1e2px] me-[-.5E+2px] gap-[var(--dynamic,1e2px)]";';
  assert.equal(await countTailwindPxSpacing("sample.ts", source), 2);
  assert.equal(countCssPxSpacing(".card { margin: 1e2px -.5E+2px; gap: 5e-1px; padding: var(--p, 2e1px); }"), 3);
});

test("ignores comments, scale utilities, dimensions, and runtime spacing values", async () => {
  const source = [
    '// className="gap-[9px]"',
    'const picker = "p-mx-sm mt-px w-[13px] h-[44px] size-[16px] border-[2px] scroll-mt-[3px]";',
    'const fixed = <Chart width={13} height={44} style={{ padding: 8 }} className="inset-(--position)" />;',
    'const dynamic = `top-[${offset}px] bottom-[var(--offset,8px)]`;',
    'const content = "[data-size=p-[13px]]:h-[22px] before:content-[\'gap-[5px]\'] [--chart-width:12px]";',
  ].join("\n");

  assert.equal(await countTailwindPxSpacing("sample.tsx", source), 0);
});

test("counts pixel lengths only in physical and logical CSS spacing declarations", () => {
  const source = `
    /* padding: 13px; */
    @supports (padding: 13px) {
      [data-note="padding: 13px"] {
        padding: 4px 6px;
        padding-inline: var(--padding, 8px);
        margin-block-start: -2.5px;
        margin-inline: calc(var(--computed, max(5px, 6px)) + 1px);
        row-gap: 2PX;
        column-gap: var(--space-md);
        gap: .5px 0;
        width: 16px;
        top: 12px;
        border-width: 1px;
        scroll-margin: 20px;
        --spacing-md: 16px;
        content: "margin: 3px;";
      }
    }`;

  assert.equal(countCssPxSpacing(source), 6);
});

test("rejects new and increased allowances and requires recording decreases and removals", () => {
  const previous = { "app/unchanged.css": 2, "ui/reduced.tsx": 2, "ui/removed.tsx": 5, "ui/grew.tsx": 1 };
  const current = { "app/unchanged.css": 2, "ui/reduced.tsx": 1, "ui/grew.tsx": 2, "ui/new.tsx": 1 };

  assert.deepEqual(findPxSpacingViolations(current, previous), [
    "Hard-coded px spacing increased from 1 to 2: ui/grew.tsx. Use the spacing scale.",
    "Hard-coded px spacing increased from 0 to 1: ui/new.tsx. Use the spacing scale.",
    "Stale px spacing baseline for ui/reduced.tsx (recorded 2, found 1). Run npm run check:architecture -- --update-px-baseline to record decreases, deletions, or reviewed renames.",
    "Stale px spacing baseline for ui/removed.tsx (recorded 5, found 0). Run npm run check:architecture -- --update-px-baseline to record decreases, deletions, or reviewed renames.",
  ]);
});

test("recording a decrease or file removal retires the allowance", () => {
  const current = { "ui/reduced.tsx": 1 };
  const updatedBaseline = { "ui/reduced.tsx": 1 };

  assert.deepEqual(findPxSpacingViolations(current, updatedBaseline), []);
  assert.deepEqual(findPxSpacingViolations({ "ui/reduced.tsx": 2, "ui/removed.tsx": 5 }, updatedBaseline), [
    "Hard-coded px spacing increased from 1 to 2: ui/reduced.tsx. Use the spacing scale.",
    "Hard-coded px spacing increased from 0 to 5: ui/removed.tsx. Use the spacing scale.",
  ]);
});
