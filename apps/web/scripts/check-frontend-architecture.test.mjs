import assert from "node:assert/strict";
import { test } from "node:test";

import {
  findForbiddenStylesheetImports,
  findForbiddenUiImports,
  validateGlobalsManifest,
} from "./check-frontend-architecture.mjs";

test("forbids static, type-only, re-exported, dynamic and CommonJS UI imports", () => {
  const cases = [
    ['import { Button as Control } from "@mantine/core";', "@mantine/core"],
    ['import "@mantine/core/styles.layer.css";', "@mantine/core/styles.layer.css"],
    ['import type { Icon } from "@phosphor-icons/react";', "@phosphor-icons/react"],
    ['export { Modal as Dialog } from "@mantine/core";', "@mantine/core"],
    ['export * from "@phosphor-icons/web";', "@phosphor-icons/web"],
    ['import(`@mantine/notifications`);', "@mantine/notifications"],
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

  const withPreflight = valid.replace(
    '@import "tailwindcss/theme.css" layer(theme);',
    '@import "tailwindcss/theme.css" layer(theme);\n@import "tailwindcss/preflight.css" layer(base);',
  );
  assert.ok(validateGlobalsManifest(withPreflight, ["app/styles/01-foundation.css"]).some((m) => /preflight/i.test(m)));

  const wrongLayerOrder = valid.replace(
    "@layer theme, base, surfaces, components, utilities;",
    "@layer theme, base, components, utilities, surfaces;",
  );
  assert.ok(validateGlobalsManifest(wrongLayerOrder, ["app/styles/01-foundation.css"]).some((m) => /must start with/i.test(m)));
});
