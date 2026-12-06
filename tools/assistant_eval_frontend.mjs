/**
 * Execute the production web citation verifier (`chat-reply.ts`, `evidence.ts`,
 * `turn-state.ts`) directly in Node without requiring `apps/web/node_modules`.
 *
 * Protocol: newline-delimited JSON requests on stdin, newline-delimited JSON
 * responses on stdout. One Node process serves an entire evaluation run.
 *
 * Optional `--override-dir <dir>` lets mutation tests substitute temporary
 * copies of specific web modules without modifying `apps/web/`.
 */

import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(here, "..", "apps", "web");

let overrideRoot = null;
const argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i += 1) {
  if (argv[i] === "--override-dir" && argv[i + 1]) {
    overrideRoot = path.resolve(argv[i + 1]);
    i += 1;
  }
}

function resolveWithRoots(relativePath) {
  const roots = overrideRoot ? [overrideRoot, webRoot] : [webRoot];
  for (const root of roots) {
    const candidate = path.join(root, relativePath);
    for (const ext of ["", ".ts", ".tsx", "/index.ts"]) {
      const full = candidate + ext;
      if (existsSync(full)) {
        return pathToFileURL(full).href;
      }
    }
  }
  return null;
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/components/locale-provider") {
      return { url: "virtual:locale-provider", shortCircuit: true };
    }
    if (specifier.startsWith("@/")) {
      const resolved = resolveWithRoots(specifier.slice(2));
      if (resolved) {
        return { url: resolved, shortCircuit: true };
      }
    } else if (
      (specifier.startsWith("./") || specifier.startsWith("../")) &&
      context.parentURL?.startsWith("file:")
    ) {
      const parentFile = fileURLToPath(context.parentURL);
      const activeRoot =
        overrideRoot && parentFile.startsWith(overrideRoot + path.sep) ? overrideRoot : webRoot;
      const candidate = path.resolve(path.dirname(parentFile), specifier);
      const rel = path.relative(activeRoot, candidate);
      if (!rel.startsWith("..") && !path.isAbsolute(rel)) {
        const resolved = resolveWithRoots(rel);
        if (resolved) {
          return { url: resolved, shortCircuit: true };
        }
      }
      for (const ext of ["", ".ts", ".tsx", "/index.ts"]) {
        const full = candidate + ext;
        if (existsSync(full)) {
          return { url: pathToFileURL(full).href, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url === "virtual:locale-provider") {
      return {
        format: "module",
        shortCircuit: true,
        source: `
          export const DEFAULT_DISPLAY_TIME_ZONE = "Europe/London";
          export function isValidTimeZone(value) {
            try {
              new Intl.DateTimeFormat("en-GB", { timeZone: value }).format();
              return true;
            } catch {
              return false;
            }
          }
        `,
      };
    }
    return nextLoad(url, context);
  },
});

const chatReplyUrl = resolveWithRoots("workspace/assistant/chat-reply.ts");
const evidenceUrl = resolveWithRoots("workspace/assistant/evidence.ts");
const turnStateUrl = resolveWithRoots("workspace/assistant/turn-state.ts");

const { replyText, verifiedInterruptedLines, verifiedLines } = await import(chatReplyUrl);
const { citationPreview, completedEvidence, evidenceHref } = await import(evidenceUrl);
const {
  INITIAL_TURN_STORE,
  assistantMessageForUserTurn,
  beginTurnAttempt,
  settleTurnAttempt,
} = await import(turnStateUrl);

function serializeLine(line, locale, timeZone) {
  const copy = (zh, en) => (locale === "zh" ? zh : en);
  const evidence = line.evidence;
  const preview = evidence ? citationPreview(evidence, locale, timeZone) : null;
  const href = evidence ? evidenceHref(evidence) : null;
  return {
    text: line.text,
    rendered: replyText(line, locale, timeZone, copy),
    evidence: evidence
      ? {
          evidenceId: evidence.evidenceId,
          tool: evidence.tool,
          source: evidence.source,
          publisher: evidence.publisher ?? null,
          arguments: evidence.arguments ?? {},
          href,
          preview,
        }
      : null,
  };
}

function parityProjection(lines) {
  return lines.map((item) => ({
    text: item.text,
    rendered: item.rendered,
    evidenceId: item.evidence?.evidenceId ?? null,
    tool: item.evidence?.tool ?? null,
    href: item.evidence?.href ?? null,
    previewHref: item.evidence?.preview?.href ?? null,
    previewFact: item.evidence?.preview?.fact ?? null,
    previewDate: item.evidence?.preview?.date ?? null,
    previewTitle: item.evidence?.preview?.title ?? null,
    previewScope: item.evidence?.preview?.scope ?? null,
  }));
}

function inspectMessage(message, locale, timeZone) {
  if (!message) {
    return {
      completedEvidenceIds: [],
      verifiedLines: [],
      interruptedLines: [],
    };
  }
  const refs = completedEvidence(message);
  const lines = verifiedLines(message, locale, timeZone);
  const interrupted = verifiedInterruptedLines(message, locale, timeZone);
  return {
    completedEvidenceIds: [...refs.keys()],
    verifiedLines: lines.map((line) => serializeLine(line, locale, timeZone)),
    interruptedLines: interrupted.map((line) => serializeLine(line, locale, timeZone)),
  };
}

function handle(request) {
  const locale = request.locale === "zh" ? "zh" : "en";
  const timeZone =
    typeof request.timeZone === "string" && request.timeZone ? request.timeZone : "Europe/London";
  const liveMessage = request.liveMessage ?? null;
  const storedMessages = Array.isArray(request.storedMessages) ? request.storedMessages : [];
  const userMessageId = typeof request.userMessageId === "string" ? request.userMessageId : "";

  const live = inspectMessage(liveMessage, locale, timeZone);
  const storedAssistant = userMessageId
    ? assistantMessageForUserTurn(storedMessages, userMessageId)
    : null;
  const stored = inspectMessage(storedAssistant, locale, timeZone);

  const started = beginTurnAttempt(INITIAL_TURN_STORE, {
    attemptId: 1,
    userMessageId: userMessageId || "eval-user",
    prompt: typeof request.prompt === "string" ? request.prompt : "",
    requestContext: {},
    turnContext: {},
    card: null,
  });
  const settled = settleTurnAttempt(started, {
    attemptId: 1,
    assistantMessage: liveMessage,
    isAbort: Boolean(request.isAbort),
    isDisconnect: Boolean(request.isDisconnect),
    isError: Boolean(request.isError),
    sawFinish: request.sawFinish !== false,
    sawAbort: Boolean(request.sawAbort),
    finishReason: request.finishReason ?? undefined,
    errorCode: request.errorCode ?? undefined,
    snapshotId: request.snapshotId ?? undefined,
    locale,
    timeZone,
  });
  const record = settled.store.turns[userMessageId || "eval-user"];

  return {
    live,
    stored,
    storedAssistantFound: Boolean(storedAssistant),
    settledStatus: record?.status ?? null,
    settledErrorCode: record?.errorCode ?? null,
    announcement: settled.announcement ?? null,
    storedParity:
      Boolean(storedAssistant) &&
      JSON.stringify(parityProjection(live.verifiedLines)) ===
        JSON.stringify(parityProjection(stored.verifiedLines)),
  };
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const raw of rl) {
  if (!raw.trim()) continue;
  const payload = JSON.parse(raw);
  const response = handle(payload);
  process.stdout.write(JSON.stringify(response) + "\n");
}
