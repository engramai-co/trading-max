import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { gzipSync } from "node:zlib";
import { entryCssByRoute } from "./record-bundle-baseline.mjs";
import { bundleSizeViolations, initialBundleViolations } from "./check-initial-bundle.mjs";

const budget = { routes: { "/": { js: 400000, css: 70000 } }, exceptions: [] };
const sizes = (js, css) => [{ route: "/", firstLoadJsGzipBytes: js, entryCssGzipBytes: css }];

test("checks JS and CSS independently at both gzip growth limits", () => {
  assert.deepEqual(bundleSizeViolations(sizes(405120, 71400), budget), []);
  const errors = bundleSizeViolations(sizes(405121, 71401), budget);
  assert.equal(errors.length, 2);
  assert.match(errors[0], /js.*5121/);
  assert.match(errors[1], /css.*1401/);
});

test("fails closed for missing route budgets and missing asset sizes", () => {
  assert.match(bundleSizeViolations([{ route: "/new" }], budget)[0], /missing budget/);
  assert.equal(bundleSizeViolations(sizes(undefined, 0), budget).length, 2);
});

test("measures entry CSS once per route in literal and compact client manifests", async t => {
  const dir = await mkdtemp(join(tmpdir(), "trading-max-bundle-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const app = join(dir, "server/app");
  const manifest = "page_client-reference-manifest.js";
  await mkdir(join(app, "settings"), { recursive: true });
  await writeFile(join(app, manifest), `
    globalThis.__RSC_MANIFEST = globalThis.__RSC_MANIFEST || {};
    globalThis.__RSC_MANIFEST["/page"] = {"entryCSSFiles":{"layout":[{"path":"app.css"}]}};
  `);
  await writeFile(join(app, "settings", manifest), `
    (() => {
      const s = ["app.css"], l = [{path: s[0]}];
      (globalThis.__RSC_MANIFEST ??= {})["/settings/page"] = {entryCSSFiles: {layout: l, page: l}};
    })();
  `);
  const css = "body{color:red}";
  await writeFile(join(dir, "app.css"), css);
  const byRoute = await entryCssByRoute(dir);
  const expected = { rawBytes: css.length, gzipBytes: gzipSync(css, { level: 9 }).length, chunkCount: 1 };
  assert.deepEqual(byRoute.get("/"), expected);
  assert.deepEqual(byRoute.get("/settings"), expected);

  await writeFile(join(app, "settings", manifest), 'globalThis.__RSC_MANIFEST = {"/page": {entryCSSFiles: {}}};');
  await assert.rejects(entryCssByRoute(dir), /settings: missing entryCSSFiles/);
  await rm(join(app, "settings", manifest));
  await writeFile(join(dir, "app.css"), "");
  await assert.rejects(entryCssByRoute(dir), /Empty bundle asset/);
  await rm(join(dir, "app.css"));
  await assert.rejects(entryCssByRoute(dir), { code: "ENOENT" });
});

test("limits temporary exceptions by route, asset, bytes and expiry", () => {
  const exception = { route: "/", asset: "js", maxBytes: 406000, until: "2027-01-01", reason: "Synthetic" };
  const temporary = { ...budget, exceptions: [exception] };
  assert.deepEqual(bundleSizeViolations(sizes(406000, 70000), temporary, "2026-12-31"), []);
  assert.equal(bundleSizeViolations(sizes(406001, 71401), temporary, "2026-12-31").length, 2);
  assert.match(bundleSizeViolations(sizes(400000, 70000), temporary, "2027-01-01")[0], /expired/);
  const invalid = { ...budget, exceptions: [{ ...exception, until: "2027-02-31" }] };
  assert.match(bundleSizeViolations(sizes(406000, 70000), invalid, "2026-12-31")[0], /invalid/);
});

const shared = "static/chunks/shared.js";
const settings = "static/chunks/settings.js";
const onDemand = "static/chunks/assistant.js";
const radix = "[project]/node_modules/@radix-ui/react-dialog/dist/index.mjs [app-client] (ecmascript)";
const foldedRadix = "[project]/node_modules/@radix-ui/react-tooltip/dist/index.mjs";
const routes = ["/", "/settings"];
const graph = [
  { type: "group", route: "/", kind: "bootstrap", outputs: [shared] },
  { type: "group", route: "/settings", kind: "bootstrap", outputs: [shared] },
  { type: "group", route: "/settings", kind: "render_dependent", outputs: [settings] },
  { type: "group", route: "/settings", kind: "async", outputs: [onDemand] },
  { type: "output", route: "/", filename: shared, coverage: "exact", modules: ["[project]/workspace/shell.tsx"] },
  { type: "output", route: "/settings", filename: settings, coverage: "exact", modules: ["[project]/workspace/settings.tsx"] },
  { type: "output", route: "/settings", filename: onDemand, coverage: "exact", modules: ["[project]/workspace/assistant/sidebar.tsx"] },
  { type: "part", route: "/settings", filename: onDemand, source_path: foldedRadix },
];

test("allows Radix in an on-demand chunk with complete initial coverage", async () => {
  assert.deepEqual(await initialBundleViolations(routes, graph), []);
});

test("detects an eager Radix import on a single route", async () => {
  const eager = [...graph, { type: "group", route: "/settings", kind: "render_dependent", outputs: [onDemand] }];
  assert.deepEqual(await initialBundleViolations(routes, eager), [`/settings: ${foldedRadix} in ${onDemand}`]);
});

test("detects a package listed as an initial module", async () => {
  const eager = [...graph, { type: "output", route: "/settings", filename: settings, coverage: "exact", modules: [radix] }];
  assert.deepEqual(await initialBundleViolations(routes, eager), [`/settings: ${radix} in ${settings}`]);
});

test("fails when initial module membership or a route's groups are unavailable", async () => {
  const incomplete = [graph[0]];
  assert.deepEqual(await initialBundleViolations(routes, incomplete), [
    `/: missing module coverage for ${shared}`,
    "/settings: missing initial client chunk groups",
  ]);
});
