import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { extname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const repoRoot = fileURLToPath(new URL("../", import.meta.url));
const defaultTsPath = resolve(repoRoot, "apps/web/node_modules/typescript/lib/typescript.js");
const tsModulePath = process.env.TRADING_MAX_TYPESCRIPT_PATH || defaultTsPath;

let ts;
try {
  const require = createRequire(import.meta.url);
  ts = require(tsModulePath);
} catch {
  process.stderr.write(
    `TypeScript compiler not found at ${tsModulePath}. `
    + "Run 'npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund'.\n",
  );
  process.exit(2);
}

const SCRIPT_KIND_BY_EXT = new Map([
  [".ts", ts.ScriptKind.TS],
  [".mts", ts.ScriptKind.TS],
  [".cts", ts.ScriptKind.TS],
  [".tsx", ts.ScriptKind.TSX],
  [".js", ts.ScriptKind.JS],
  [".mjs", ts.ScriptKind.JS],
  [".cjs", ts.ScriptKind.JS],
  [".jsx", ts.ScriptKind.JSX],
]);

function getLineEnd(lineStarts, textLength, lineIdx) {
  return lineIdx + 1 < lineStarts.length ? lineStarts[lineIdx + 1] : textLength;
}

function classifyCommentKind(text, lineStarts, item, wrapper) {
  const startLineIdx = item.line - 1;
  const endLineIdx = item.end_line - 1;
  const checkStart = wrapper && wrapper.start_line === item.line ? wrapper.start : item.start;
  const checkEnd = wrapper && wrapper.end_line === item.end_line ? wrapper.end : item.end;
  const before = text.slice(lineStarts[startLineIdx], checkStart);
  if (item.style === "line" || item.style === "shebang") {
    return before.trim() === "" ? "full-line" : "trailing";
  }
  const after = text.slice(checkEnd, getLineEnd(lineStarts, text.length, endLineIdx));
  return before.trim() === "" && after.trim() === "" ? "full-line" : "trailing";
}

function addLineSpan(spansByLine, lineIdx, start, end) {
  if (end <= start) return;
  let spans = spansByLine.get(lineIdx);
  if (!spans) {
    spans = [];
    spansByLine.set(lineIdx, spans);
  }
  spans.push([start, end]);
}

function computeCleanLines(text, lineStarts, comments, wrappers) {
  const spansByLine = new Map();
  const textLength = text.length;

  for (const item of comments) {
    for (let lineIdx = item.line - 1; lineIdx <= item.end_line - 1; lineIdx += 1) {
      const lineStart = lineStarts[lineIdx];
      const lineEnd = getLineEnd(lineStarts, textLength, lineIdx);
      addLineSpan(
        spansByLine,
        lineIdx,
        Math.max(item.start, lineStart),
        Math.min(item.end, lineEnd),
      );
    }
  }

  for (const wrapper of wrappers) {
    for (let lineIdx = wrapper.start_line - 1; lineIdx <= wrapper.end_line - 1; lineIdx += 1) {
      if (!spansByLine.has(lineIdx)) {
        spansByLine.set(lineIdx, []);
      }
    }
    addLineSpan(spansByLine, wrapper.start_line - 1, wrapper.start, wrapper.start + 1);
    if (wrapper.end > wrapper.start) {
      addLineSpan(spansByLine, wrapper.end_line - 1, wrapper.end - 1, wrapper.end);
    }
  }

  const cleanLines = [];
  const touched = Array.from(spansByLine.keys()).sort((a, b) => a - b);
  for (const lineIdx of touched) {
    const lineStart = lineStarts[lineIdx];
    const lineEnd = getLineEnd(lineStarts, textLength, lineIdx);
    const spans = spansByLine.get(lineIdx);
    spans.sort((a, b) => a[0] - b[0]);
    let cursor = lineStart;
    let hasCode = false;
    for (const [spanStart, spanEnd] of spans) {
      if (spanStart > cursor && text.slice(cursor, spanStart).trim() !== "") {
        hasCode = true;
        break;
      }
      if (spanEnd > cursor) {
        cursor = spanEnd;
      }
    }
    if (!hasCode && cursor < lineEnd && text.slice(cursor, lineEnd).trim() !== "") {
      hasCode = true;
    }
    if (!hasCode) {
      cleanLines.push(lineIdx + 1);
    }
  }
  return cleanLines;
}

function registerWrapper(sourceFile, jsxExprSpan, wrapperIds, wrappers) {
  if (!jsxExprSpan) return null;
  const key = `${jsxExprSpan[0]}:${jsxExprSpan[1]}`;
  const existing = wrapperIds.get(key);
  if (existing !== undefined) return existing;
  const start = jsxExprSpan[0];
  const end = jsxExprSpan[1];
  const startPos = sourceFile.getLineAndCharacterOfPosition(start);
  const endPos = sourceFile.getLineAndCharacterOfPosition(end > start ? end - 1 : end);
  const id = wrappers.length;
  wrapperIds.set(key, id);
  wrappers.push({
    start,
    end,
    start_line: startPos.line + 1,
    end_line: endPos.line + 1,
  });
  return id;
}

function scanTriviaSpan(
  sourceFile,
  text,
  spanStart,
  spanEnd,
  languageVariant,
  seen,
  out,
  jsxExprSpan,
  wrapperIds,
  wrappers,
) {
  if (spanEnd <= spanStart) return;
  const slice = text.slice(spanStart, spanEnd);
  const scanner = ts.createScanner(ts.ScriptTarget.Latest, false, languageVariant, slice);
  while (true) {
    const token = scanner.scan();
    if (token === ts.SyntaxKind.EndOfFileToken) break;
    if (
      token !== ts.SyntaxKind.SingleLineCommentTrivia
      && token !== ts.SyntaxKind.MultiLineCommentTrivia
      && token !== ts.SyntaxKind.ShebangTrivia
    ) {
      continue;
    }
    const start = spanStart + scanner.getTokenPos();
    const end = spanStart + scanner.getTextPos();
    const key = `${start}:${end}`;
    if (seen.has(key)) continue;
    seen.add(key);

    const style = token === ts.SyntaxKind.ShebangTrivia
      ? "shebang"
      : token === ts.SyntaxKind.SingleLineCommentTrivia
        ? "line"
        : "block";
    const rawSlice = text.slice(start, end);
    const rawText = style === "block" ? rawSlice : rawSlice.replace(/\r+$/, "");
    const startPos = sourceFile.getLineAndCharacterOfPosition(start);
    const endPos = sourceFile.getLineAndCharacterOfPosition(end > start ? end - 1 : end);
    const wrapperId = registerWrapper(sourceFile, jsxExprSpan, wrapperIds, wrappers);

    out.push({
      start,
      end,
      line: startPos.line + 1,
      column: startPos.character,
      end_line: endPos.line + 1,
      style,
      text: rawText,
      jsx_wrapper_id: wrapperId,
    });
  }
}

function scanFileSource(filePath, text) {
  const ext = extname(filePath).toLowerCase();
  const scriptKind = SCRIPT_KIND_BY_EXT.get(ext) ?? ts.ScriptKind.TS;
  const languageVariant = (scriptKind === ts.ScriptKind.TSX || scriptKind === ts.ScriptKind.JSX)
    ? ts.LanguageVariant.JSX
    : ts.LanguageVariant.Standard;
  const sourceFile = ts.createSourceFile(filePath, text, ts.ScriptTarget.Latest, true, scriptKind);
  const seen = new Set();
  const comments = [];
  const wrapperIds = new Map();
  const wrappers = [];

  function visit(node, emptyJsxExprSpan) {
    const isEmptyJsxExpr = ts.isJsxExpression(node) && node.expression === undefined;
    const currentJsxSpan = isEmptyJsxExpr
      ? [node.getStart(sourceFile, false), node.end]
      : emptyJsxExprSpan;

    const children = node.getChildren(sourceFile);
    if (children.length === 0) {
      const tokenStart = node.getStart(sourceFile, false);
      if (node.kind !== ts.SyntaxKind.JsxText && tokenStart > node.pos) {
        const wrapperForToken = (
          currentJsxSpan !== null
          && node.kind === ts.SyntaxKind.CloseBraceToken
          && node.end === currentJsxSpan[1]
        )
          ? currentJsxSpan
          : null;
        scanTriviaSpan(
          sourceFile,
          text,
          node.pos,
          tokenStart,
          languageVariant,
          seen,
          comments,
          wrapperForToken,
          wrapperIds,
          wrappers,
        );
      }
      return;
    }

    for (const child of children) {
      visit(child, currentJsxSpan);
    }
  }

  visit(sourceFile, null);
  comments.sort((a, b) => a.start - b.start);

  const lineStarts = sourceFile.getLineStarts();
  let headerCursor = text.startsWith("\ufeff") ? 1 : 0;
  let stillHeader = true;
  const serializedComments = comments.map((item) => {
    const isHeader = stillHeader && text.slice(headerCursor, item.start).trim() === "";
    if (isHeader) {
      headerCursor = item.end;
    } else {
      stillHeader = false;
    }
    const wrapper = item.jsx_wrapper_id !== null ? wrappers[item.jsx_wrapper_id] : null;
    return {
      line: item.line,
      end_line: item.end_line,
      style: item.style,
      kind: classifyCommentKind(text, lineStarts, item, wrapper),
      is_header: isHeader,
      at_file_start: item.start === 0,
      text: item.text,
      jsx_wrapper_id: item.jsx_wrapper_id,
    };
  });

  return {
    comments: serializedComments,
    jsx_wrappers: wrappers.map((wrapper) => ({
      start_line: wrapper.start_line,
      end_line: wrapper.end_line,
    })),
    clean_lines: computeCleanLines(text, lineStarts, comments, wrappers),
  };
}

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function main() {
  const payload = JSON.parse(await readStdin());
  const files = payload.files ?? [];
  const results = {};
  for (const entry of files) {
    const text = await readFile(entry.abs_path, "utf8");
    results[entry.rel_path] = scanFileSource(entry.abs_path, text);
  }
  process.stdout.write(JSON.stringify(results));
}

await main();
