import { readdir, readFile, stat, writeFile } from "node:fs/promises";
import { extname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import postcss from "postcss";
import { compile } from "tailwindcss";
import ts from "typescript";

const root = fileURLToPath(new URL("../", import.meta.url));
const pxBaselineFile = new URL("./px-spacing-baseline.json", import.meta.url);
const deferredStyles = ["workspace/assistant/readings.css", "workspace/assistant/research.css"];
const themeStylesheet = "app/shadcn-theme.css";
const allowedCss = new Set(["app/globals.css", themeStylesheet, ...deferredStyles]);
const stylesDirectory = "app/styles/";
const stylesheetLineBudget = 900;
const stylesheetLineLength = 160;
const rawColourAllowlist = new Set(["lib/color-scheme.ts"]);
const generatedDirectories = new Set(["node_modules", ".next", ".run", "test-results", "playwright-report"]);
const sourceExtensions = new Set([".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"]);

const expectedLayerOrder = "@layer theme, base, surfaces, components, utilities;";
const expectedDarkVariant = '@custom-variant dark (&:where([data-tm-color-scheme="dark"], [data-tm-color-scheme="dark"] *));';
const requiredToolchainImports = [
  '@import "tailwindcss/theme.css" layer(theme);',
  '@import "tailwindcss/preflight.css" layer(base);',
  '@import "tailwindcss/utilities.css" layer(utilities) source(none);',
  '@import "tw-animate-css";',
  '@import "shadcn/tailwind.css";',
];
const themeImport = '@import "./shadcn-theme.css";';
const sourceDirectives = [
  '@source "../{app,components,lib,ui,workspace}/**/*.{js,jsx,ts,tsx,mjs,cjs,mts,cts}";',
  '@source not "../**/*.{test,spec}.*";',
  '@source not "../**/{tests,__tests__,__mocks__}/**";',
];

function isForbiddenUiPackage(specifier) {
  return specifier.startsWith("@mantine/") || specifier.startsWith("@phosphor-icons/")
    || specifier.startsWith("@radix-ui/") || /^(?:cmdk|radix-ui)(?:\/|$)/.test(specifier);
}

const forbiddenScopes = new Set(["@mantine", "@phosphor-icons", "@radix-ui"]);

function isStringRaw(tag) {
  return ts.isPropertyAccessExpression(tag) && ts.isIdentifier(tag.expression)
    && tag.expression.text === "String" && tag.name.text === "raw";
}

function moduleArgumentParts(node) {
  const expression = ts.skipOuterExpressions(node);
  if (ts.isStringLiteralLike(expression)) return [expression.text];
  if (ts.isTaggedTemplateExpression(expression) && isStringRaw(expression.tag)) {
    return templateParts(expression.template, true);
  }
  if (ts.isTemplateExpression(expression)) return templateParts(expression, false);
  if (ts.isBinaryExpression(expression) && expression.operatorToken.kind === ts.SyntaxKind.PlusToken) {
    return [...moduleArgumentParts(expression.left), ...moduleArgumentParts(expression.right)];
  }
  return [null];
}

function templateParts(template, raw) {
  const text = (part) => (raw ? part.rawText : undefined) ?? part.text;
  if (ts.isNoSubstitutionTemplateLiteral(template)) return [text(template)];
  return [
    text(template.head),
    ...template.templateSpans.flatMap((span) => [...moduleArgumentParts(span.expression), text(span.literal)]),
  ];
}

function forbiddenModuleArgument(node) {
  const parts = [];
  for (const part of moduleArgumentParts(node)) {
    const last = parts.length - 1;
    if (part === "") continue;
    if (part !== null && typeof parts[last] === "string") parts[last] += part;
    else if (part !== null || parts[last] !== null) parts.push(part);
  }
  const prefix = typeof parts[0] === "string" ? parts[0] : "";
  if (isForbiddenUiPackage(prefix)) return prefix;
  if (forbiddenScopes.has(prefix) && parts[1] === null && parts[2]?.startsWith("/")) return prefix;
  return undefined;
}

export function findForbiddenUiImports(filePath, source) {
  return findForbiddenUiImportsInTree(ts.createSourceFile(filePath, source, ts.ScriptTarget.Latest, true));
}

function findForbiddenUiImportsInTree(tree) {
  const found = new Set();

  function record(specifier) {
    if (isForbiddenUiPackage(specifier)) found.add(specifier);
  }

  function visit(node) {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
      if (node.moduleSpecifier && ts.isStringLiteralLike(node.moduleSpecifier)) {
        record(node.moduleSpecifier.text);
      }
    } else if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)) {
      const specifier = node.moduleReference.expression;
      if (specifier && ts.isStringLiteralLike(specifier)) record(specifier.text);
    } else if (
      ts.isCallExpression(node)
      && (node.expression.kind === ts.SyntaxKind.ImportKeyword
        || (ts.isIdentifier(node.expression) && node.expression.text === "require"))
      && node.arguments.length >= 1
    ) {
      const specifier = forbiddenModuleArgument(node.arguments[0]);
      if (specifier) found.add(specifier);
    } else if (
      ts.isImportTypeNode(node)
      && ts.isLiteralTypeNode(node.argument)
      && ts.isStringLiteralLike(node.argument.literal)
    ) {
      record(node.argument.literal.text);
    }
    ts.forEachChild(node, visit);
  }

  visit(tree);
  return [...found].sort();
}

function readCssString(source, start) {
  const quote = source[start];
  let value = "";
  let i = start + 1;
  while (i < source.length && source[i] !== quote && source[i] !== "\n") {
    if (source[i] === "\\") i += 1;
    value += source[i] ?? "";
    i += 1;
  }
  return { end: i + 1, value };
}

function cssCommentEnd(source, start) {
  const close = source.indexOf("*/", start + 2);
  return close < 0 ? source.length : close + 2;
}

function skipCssSpaceAndComments(source, start) {
  let i = start;
  while (i < source.length) {
    if (/\s/.test(source[i])) i += 1;
    else if (source.startsWith("/*", i)) i = cssCommentEnd(source, i);
    else break;
  }
  return i;
}

function readImportUrl(source, start) {
  let i = skipCssSpaceAndComments(source, start);
  if (source[i] === '"' || source[i] === "'") return readCssString(source, i).value;
  if (!/^url\(/i.test(source.slice(i, i + 4))) return undefined;
  i = skipCssSpaceAndComments(source, i + 4);
  if (source[i] === '"' || source[i] === "'") return readCssString(source, i).value;
  return /^[^\s)]*/.exec(source.slice(i))[0];
}

export function findForbiddenStylesheetImports(source) {
  const found = new Set();
  let i = 0;
  while (i < source.length) {
    if (source.startsWith("/*", i)) {
      i = cssCommentEnd(source, i);
    } else if (source[i] === '"' || source[i] === "'") {
      i = readCssString(source, i).end;
    } else if (source[i] === "\\") {
      i += 2;
    } else if (/^@import(?![\w-])/i.test(source.slice(i, i + 8))) {
      const url = readImportUrl(source, i + "@import".length);
      if (url && isForbiddenUiPackage(url)) found.add(url);
      i += "@import".length;
    } else {
      i += 1;
    }
  }
  return [...found].sort();
}

const cssSpacingProperty = /^(?:(?:padding|margin)(?:-(?:top|right|bottom|left|(?:block|inline)(?:-start|-end)?))?|(?:(?:grid-)?(?:row-|column-)?|grid-)gap)$/i;
const cssInsetProperty = /^(?:top|right|bottom|left|inset(?:-(?:block|inline)(?:-start|-end)?)?)$/i;
const spacingUtility = /^-?(?:[pm](?:[xytrbles]|bs|be)?|gap(?:-[xy])?|space-[xy]|inset(?:-[xyse]|-bs|-be)?|top|right|bottom|left|start|end)-\[/;
const arbitraryProperty = /^\[([\w-]+):/;
const utilityPxCounts = new Map();

async function readSpacingCompilerCss() {
  const files = [new URL(import.meta.resolve("tailwindcss/theme.css")), join(root, themeStylesheet)];
  const sources = await Promise.all(files.map((file) => readFile(file, "utf8")));
  const tokens = new Set();
  for (const source of sources) {
    postcss.parse(source).walkAtRules("theme", (rule) => {
      rule.walkDecls(/^--spacing(?:-|$)/, ({ prop }) => tokens.add(prop));
    });
  }
  const references = [...tokens].map((token) => `${token}: var(${token});`).join("\n");
  return `@theme reference inline {\n${references}\n}\n@tailwind utilities;`;
}

const spacingCompilerCss = await readSpacingCompilerCss();

function getUtility(candidate) {
  let start = 0;
  let depth = 0;
  for (let i = 0; i < candidate.length; i++) {
    const char = candidate[i];
    if (char === "\\") i += 1;
    else if (char === "[" || char === "(") depth += 1;
    else if (char === "]" || char === ")") depth -= 1;
    else if (char === ":" && depth === 0) start = i + 1;
  }
  return candidate.slice(start).replace(/^!|!$/g, "");
}

function countPixelLengths(value) {
  const tokens = /\b(?:var|env)\(|[()]|(?<![a-z0-9.#])(?:\d*\.\d+|\d+)(?:e[+-]?\d+)?px(?![a-z0-9.-])/gi;
  let variableDepth = 0;
  let count = 0;
  for (const [token] of value.matchAll(tokens)) {
    if (token.length > 1 && token.endsWith("(")) variableDepth += 1;
    else if (variableDepth > 0 && token === "(") variableDepth += 1;
    else if (variableDepth > 0 && token === ")") variableDepth -= 1;
    else if (variableDepth === 0 && token.length > 1) count += 1;
  }
  return count;
}

async function compileSpacingUtility(utility) {
  const compiler = await compile(spacingCompilerCss);
  let count = 0;
  postcss.parse(compiler.build([utility])).walkDecls(({ prop, value }) => {
    if (cssSpacingProperty.test(prop) || cssInsetProperty.test(prop)) {
      count = countPixelLengths(value);
      return false;
    }
  });
  return count;
}

async function countUtilityPxSpacing(tree) {
  const counts = [];
  function visit(node) {
    if (ts.isStringLiteralLike(node) || ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node)) {
      for (const candidate of node.text.split(/\s+/)) {
        if (!candidate.includes("[")) continue;
        const utility = getUtility(candidate);
        const property = arbitraryProperty.exec(utility)?.[1];
        if (!spacingUtility.test(utility) && !(property && (cssSpacingProperty.test(property) || cssInsetProperty.test(property)))) {
          continue;
        }
        if (!utilityPxCounts.has(utility)) utilityPxCounts.set(utility, compileSpacingUtility(utility));
        counts.push(utilityPxCounts.get(utility));
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return (await Promise.all(counts)).reduce((total, count) => total + count, 0);
}

export function countTailwindPxSpacing(filePath, source) {
  return countUtilityPxSpacing(ts.createSourceFile(filePath, source, ts.ScriptTarget.Latest, true));
}

export function countCssPxSpacing(source, filePath) {
  let count = 0;
  postcss.parse(source, { from: filePath }).walkDecls(cssSpacingProperty, ({ value }) => {
    count += countPixelLengths(value);
  });
  return count;
}

export function findPxSpacingViolations(counts, baseline) {
  const issues = [];
  for (const [path, count] of Object.entries(counts)) {
    const previous = Object.hasOwn(baseline, path) ? baseline[path] : 0;
    if (count > previous) {
      issues.push(`Hard-coded px spacing increased from ${previous} to ${count}: ${path}. Use the spacing scale.`);
    }
  }
  for (const [path, previous] of Object.entries(baseline)) {
    const count = Object.hasOwn(counts, path) ? counts[path] : 0;
    if (count < previous) {
      issues.push(`Stale px spacing baseline for ${path} (recorded ${previous}, found ${count}). Run npm run check:architecture -- --update-px-baseline to record decreases, deletions, or reviewed renames.`);
    }
  }
  return issues;
}

function stripCssComments(source) {
  let text = "";
  let start = 0;
  let i = 0;
  while (i < source.length) {
    if (source.startsWith("/*", i)) {
      text += source.slice(start, i) + " ";
      i = cssCommentEnd(source, i);
      start = i;
    } else if (source[i] === '"' || source[i] === "'") {
      i = readCssString(source, i).end;
    } else {
      i += source[i] === "\\" ? 2 : 1;
    }
  }
  return text + source.slice(start);
}

export function validateGlobalsManifest(globalsSource, styleFiles, hasThemeStylesheet = false) {
  const issues = [];
  const lines = stripCssComments(globalsSource)
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  if (lines[0] !== expectedLayerOrder) {
    issues.push(`app/globals.css must start with "${expectedLayerOrder}"`);
  }
  const toolchainImports = [...requiredToolchainImports];
  if (hasThemeStylesheet) {
    toolchainImports.splice(toolchainImports.indexOf('@import "shadcn/tailwind.css";') + 1, 0, themeImport);
  }
  const firstStyle = toolchainImports.length + 1;
  if (toolchainImports.some((required, i) => lines[i + 1] !== required)) {
    issues.push("app/globals.css must import the Tailwind and shadcn files in order");
  }
  if (lines.at(-1) !== expectedDarkVariant) {
    issues.push(`app/globals.css must end with dark variant: ${expectedDarkVariant}`);
  }

  const expected = styleFiles.map((path) => path.slice("app/".length));
  const firstSource = lines.length - sourceDirectives.length - 1;
  if (sourceDirectives.some((directive, i) => lines[firstSource + i] !== directive)) {
    issues.push("app/globals.css must limit Tailwind sources to production code");
  }
  const styleImports = lines.slice(firstStyle, firstSource);
  if (styleImports.length !== expected.length
    || expected.some((path, i) => styleImports[i] !== `@import "./${path}" layer(surfaces);`)) {
    issues.push(`app/globals.css must import every app/styles file once in layer(surfaces), in file-name order: ${expected.join(", ")}`);
  }
  return issues;
}

async function filesUnder(directory) {
  const entries = await readdir(directory, { withFileTypes: true });
  const nested = await Promise.all(entries
    .filter((entry) => !generatedDirectories.has(entry.name))
    .map(async (entry) => {
      const path = join(directory, entry.name);
      return entry.isDirectory() ? filesUnder(path) : [path];
    }));
  return nested.flat();
}

function onlyTypes(node) {
  if (ts.isImportDeclaration(node)) {
    const clause = node.importClause;
    if (!clause || clause.name) return clause?.isTypeOnly;
    const bindings = clause.namedBindings;
    return clause.isTypeOnly || (bindings && ts.isNamedImports(bindings)
      && bindings.elements.length > 0 && bindings.elements.every(item => item.isTypeOnly));
  }
  const clause = node.exportClause;
  return node.isTypeOnly || (clause && ts.isNamedExports(clause)
    && clause.elements.length > 0 && clause.elements.every(item => item.isTypeOnly));
}

function runtimeSpecifier(node) {
  if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
    return onlyTypes(node) ? undefined : node.moduleSpecifier;
  }
  if (ts.isImportEqualsDeclaration(node) && !node.isTypeOnly && ts.isExternalModuleReference(node.moduleReference)) {
    return node.moduleReference.expression;
  }
  if (ts.isCallExpression(node) || ts.isNewExpression(node)) {
    const callee = ts.skipOuterExpressions(node.expression);
    if (callee.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(callee) && callee.text === "require")) {
      return node.arguments?.[0];
    }
  }
}

function localModule(path, target) {
  const file = target.startsWith("@/") ? resolve(root, target.slice(2))
    : target.startsWith(".") ? resolve(root, path, "..", target) : undefined;
  return file && relative(root, file);
}

export function findWorkspaceViolations(path, tree) {
  if (!(path.startsWith("lib/") || path.startsWith("components/ui/")) || path.includes(".test.")) return [];
  const violations = [];
  function visit(node) {
    const specifier = runtimeSpecifier(node);
    if (specifier) {
      const parts = moduleArgumentParts(specifier);
      const target = parts.join("");
      if (parts.includes(null)) {
        violations.push(`Unresolved shared runtime dependency: ${path} -> ${specifier.getText(tree)}`);
      } else if (localModule(path, target)?.split("/")[0] === "workspace"
        && !(path === "components/ui/text-link.tsx" && target === "@/workspace/link")) {
        violations.push(`Workspace dependency in shared module: ${path} -> ${target}`);
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return violations;
}

const transportGlobals = new Set(["fetch", "XMLHttpRequest", "WebSocket", "EventSource"]);

function isTransportReference(node) {
  if (ts.isIdentifier(node)) return transportGlobals.has(node.text);
  if (!ts.isPropertyAccessExpression(node) && !ts.isElementAccessExpression(node)) return false;
  const key = ts.isPropertyAccessExpression(node) ? node.name : node.argumentExpression;
  if (!ts.isIdentifier(key) && !ts.isStringLiteralLike(key)) return false;
  const receiver = ts.skipOuterExpressions(node.expression);
  if (["bind", "call", "apply"].includes(key.text)) return isTransportReference(receiver);
  if (!ts.isIdentifier(receiver)) return false;
  if (receiver.text === "navigator") return key.text === "sendBeacon";
  return ["globalThis", "window", "self"].includes(receiver.text) && transportGlobals.has(key.text);
}

export function findPortfolioViolations(sources) {
  const violations = new Set();
  const inspected = new Set();

  function inspect(path) {
    if (inspected.has(path)) return;
    inspected.add(path);
    const tree = ts.createSourceFile(path, sources.get(path), ts.ScriptTarget.Latest, true);
    function follow(specifier) {
      const parts = moduleArgumentParts(specifier);
      if (parts.includes(null)) {
        violations.add(`Unresolved portfolio runtime dependency: ${path} -> ${specifier.getText(tree)}`);
        return;
      }
      const target = parts.join("");
      const base = localModule(path, target);
      if (base === undefined) {
        violations.add(`External runtime import in pure portfolio dependency: ${path} -> ${target}`);
        return;
      }
      if (!base.startsWith("lib/")) {
        violations.add(`Portfolio runtime dependency outside shared lib: ${path} -> ${target}`);
        return;
      }
      const dependency = [base, `${base}.ts`, `${base}.tsx`, join(base, "index.ts"), join(base, "index.tsx")]
        .find(candidate => sources.has(candidate));
      if (dependency) inspect(dependency);
      else violations.add(`Unresolved portfolio runtime dependency: ${path} -> ${target}`);
    }

    function visit(node) {
      const specifier = runtimeSpecifier(node);
      if (specifier) follow(specifier);
      if (ts.isExpressionStatement(node) && ts.isStringLiteral(node.expression)
        && ["use client", "use server"].includes(node.expression.text)) {
        violations.add(`Framework boundary in pure portfolio dependency: ${path}`);
      } else if (ts.isVariableDeclaration(node) && node.initializer && isTransportReference(ts.skipOuterExpressions(node.initializer))) {
        violations.add(`Transport in pure portfolio dependency: ${path}`);
      } else if ((ts.isCallExpression(node) || ts.isNewExpression(node)) && isTransportReference(ts.skipOuterExpressions(node.expression))) {
        violations.add(`Transport in pure portfolio dependency: ${path}`);
      }
      ts.forEachChild(node, visit);
    }

    visit(tree);
  }
  for (const path of sources.keys()) {
    if (path.startsWith("lib/portfolio/") && !path.includes(".test.")) inspect(path);
  }
  return [...violations];
}

export async function runArchitectureCheck({ updatePxBaseline = false } = {}) {
  const violations = [];
  const pxCounts = {};
  const files = await filesUnder(root);
  const cssFiles = files.filter((file) => extname(file) === ".css");
  const hasThemeStylesheet = cssFiles.includes(join(root, themeStylesheet));
  for (const file of cssFiles) {
    const path = relative(root, file);
    const source = await readFile(file, "utf8");
    if (path.startsWith("app/")) {
      const count = countCssPxSpacing(source, file);
      if (count) pxCounts[path] = count;
    }
    for (const specifier of findForbiddenStylesheetImports(source)) {
      violations.push(`Forbidden UI stylesheet import ${specifier}: ${path}`);
    }
    if (!allowedCss.has(path) && !(path.startsWith(stylesDirectory) && !path.slice(stylesDirectory.length).includes("/"))) {
      violations.push(`Unexpected authored stylesheet: ${path}`);
    }
  }

  const styleFiles = cssFiles
    .map((file) => relative(root, file))
    .filter((path) => path.startsWith(stylesDirectory))
    .sort();
  const globals = join(root, "app/globals.css");
  if ((await stat(globals)).isFile()) {
    violations.push(...validateGlobalsManifest(await readFile(globals, "utf8"), styleFiles, hasThemeStylesheet));
  }

  const authoredStyles = [...styleFiles, ...deferredStyles];
  if (hasThemeStylesheet) authoredStyles.push(themeStylesheet);
  for (const path of authoredStyles) {
    const lines = (await readFile(join(root, path), "utf8")).split(/\r?\n/);
    if (lines.length > stylesheetLineBudget) violations.push(`${path} is ${lines.length} lines; split it (budget ${stylesheetLineBudget})`);
    let inComment = false;
    lines.forEach((line, index) => {
      const trimmed = line.trim();
      const comment = inComment || trimmed.startsWith("/*");
      if (trimmed.startsWith("/*") && !trimmed.includes("*/")) inComment = true;
      else if (inComment && trimmed.includes("*/")) inComment = false;
      if (line.length > stylesheetLineLength) violations.push(`${path}:${index + 1} is longer than ${stylesheetLineLength} characters`);
      if (!comment && (trimmed.split(";").length > 2 || (trimmed.includes("{") && trimmed.includes(";")))) {
        violations.push(`${path}:${index + 1} has more than one declaration; format one per line`);
      }
    });
  }

  const sharedSources = new Map();
  const sourceFiles = files.filter((file) => sourceExtensions.has(extname(file)));
  for (const file of sourceFiles) {
    const path = relative(root, file);
    const source = await readFile(file, "utf8");
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
    violations.push(...findWorkspaceViolations(path, tree));
    if (path.startsWith("lib/")) sharedSources.set(path, source);
    if (file.endsWith(".ts") || file.endsWith(".tsx")) {
      const count = await countUtilityPxSpacing(tree);
      if (count) pxCounts[path] = count;
    }
    for (const specifier of findForbiddenUiImportsInTree(tree)) {
      violations.push(`Forbidden UI import ${specifier}: ${path}`);
    }
    if (/from\s+["']recharts["']/.test(source)) violations.push(`Recharts import: ${path}`);
    if (/echarts\.init|import\(["']echarts["']\)/.test(source) && path !== "ui/charts/use-echarts.ts") {
      violations.push(`Direct ECharts lifecycle outside shared hook: ${path}`);
    }
    if (path !== "lib/api-schema.ts" && /\/v1\/dashboard(?:["'`?]|$)/.test(source)) {
      violations.push(`Monolithic dashboard API used instead of an interface lens: ${path}`);
    }
    if (/from\s+["']@\/lib\/(?:data|analysis|settings)["']/.test(source)) {
      violations.push(`Legacy server page loader used instead of an interface lens: ${path}`);
    }
    if (/#[0-9a-fA-F]{3,8}\b/.test(source) && !path.includes(".test.") && !rawColourAllowlist.has(path)) {
      violations.push(`Raw colour outside theme/palette: ${path}`);
    }
  }

  violations.push(...findPortfolioViolations(sharedSources));

  const orderedCounts = Object.fromEntries(Object.entries(pxCounts).sort(([a], [b]) => a.localeCompare(b)));
  if (updatePxBaseline) {
    if (!violations.length) {
      await writeFile(pxBaselineFile, `${JSON.stringify(orderedCounts, null, 2)}\n`, "utf8");
      console.log("Updated scripts/px-spacing-baseline.json.");
    }
  } else {
    const baseline = JSON.parse(await readFile(pxBaselineFile, "utf8"));
    violations.push(...findPxSpacingViolations(orderedCounts, baseline));
  }
  return violations;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const options = process.argv.slice(2);
  if (options.length > 1 || (options.length === 1 && options[0] !== "--update-px-baseline")) {
    console.error("Usage: npm run check:architecture -- [--update-px-baseline]");
    process.exit(1);
  }
  const violations = await runArchitectureCheck({ updatePxBaseline: options.length === 1 });
  if (violations.length) {
    console.error(["Frontend architecture check failed:", ...violations.map((item) => `- ${item}`)].join("\n"));
    process.exit(1);
  }
  console.log("Frontend architecture check passed.");
}
