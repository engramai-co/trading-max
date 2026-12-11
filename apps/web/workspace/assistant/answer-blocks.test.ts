import { readUIMessageStream, type UIMessage, type UIMessageChunk } from "ai";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { VerifiedBlockReply } from "./answer-blocks";
import { answerBlocks, readTurnOutcome, turnOutcomeText, type AnswerBlock, type TurnOutcome } from "./chat-reply";
import { blockCitation, citationPreview, sourceLabel, type Evidence } from "./evidence";
import { beginTurnAttempt, INITIAL_TURN_STORE, settleTurnAttempt } from "./turn-state";

const en = (_zh: string, text: string) => text;
const zh = (text: string) => text;
const zone = "Europe/London";
const account: Evidence = {
  source: "account", tool: "portfolio_overview", evidenceId: "ev_account",
  arguments: { snapshotId: "synthetic", scope: "isa", field: "/data/total_value_gbp" },
};
const holding: Evidence = {
  source: "holdings", tool: "list_holdings", evidenceId: "ev_holding",
  arguments: { snapshotId: "synthetic", scope: "isa", ticker: "SYNT", field: "/data/items/0/current_value_gbp" },
};
const first = { attempt_id: "att_fixture", block_id: "blk_first", seq: 1, text: "ISA holds £120, including SYNT at £48.", citations: [account, holding] };
const second = { ...first, block_id: "blk_second", seq: 2, text: " SYNT makes up a substantial share.", citations: [] };

vi.mock("@/components/locale-provider", () => ({
  useLocale: () => ({ locale: "en", timeZone: zone }),
}));
vi.mock("./cards", () => ({
  EvidenceLink: ({ evidence }: { evidence: Evidence }) => createElement("a", {
    href: citationPreview(evidence, "en", zone)?.href,
  }, sourceLabel(evidence, en)),
}));

function block(data: AnswerBlock) {
  return { type: "data-maxai-block", data } as const;
}

function outcome(value: TurnOutcome) {
  return { type: "data-turn-outcome", data: { attempt_id: first.attempt_id, outcome: value } } as const;
}

function renderReply(message: UIMessage, t = en) {
  return renderToStaticMarkup(createElement(VerifiedBlockReply, {
    blocks: answerBlocks(message),
    status: turnOutcomeText(readTurnOutcome(message), t),
  }));
}

it("renders the first verified block and its citations while the next SSE chunk is withheld", async () => {
  let source!: ReadableStreamDefaultController<UIMessageChunk>;
  const stream = new ReadableStream<UIMessageChunk>({ start(controller) { source = controller; } });
  const reader = readUIMessageStream({ stream, terminateOnError: true }).getReader();
  source.enqueue(block(first));
  const initial = renderReply((await reader.read()).value!);
  expect(initial).toContain(first.text);
  expect(initial).toContain("snapshotId=synthetic");
  expect(initial).toContain("/holdings?");
  expect(initial).not.toContain(second.text.trim());

  source.enqueue(block(second));
  const expanded = renderReply((await reader.read()).value!);
  expect(expanded).toContain(second.text.trim());
  expect(expanded.indexOf(first.text)).toBeLessThan(expanded.indexOf(second.text.trim()));
  source.enqueue(outcome("partial"));
  source.close();

  const live = renderReply((await reader.read()).value!);
  const replay: UIMessage = JSON.parse(JSON.stringify({
    id: "saved_reply", role: "assistant", parts: [block(first), block(second), outcome("partial")],
  }));
  expect(live).toBe(renderReply(replay));
  expect(live).toContain("This response only addresses part of your request.");
  expect((await reader.read()).done).toBe(true);
});

it.each([
  ["answered", "", "", "completed"],
  ["partial", "这次回复只回答了部分内容。", "This response only addresses part of your request.", "completed"],
  ["unable", "未能核实回答所需的数据。", "The data needed to answer could not be verified.", "completed"],
  ["interrupted", "回复生成已中断。", "The response was interrupted.", "stopped"],
  ["failed", "生成回复时出错。", "An error occurred while generating the response.", "failed"],
] as const)("renders the %s outcome in both locales and keeps the server's status", (value, chinese, english, status) => {
  const message: UIMessage = { id: "reply", role: "assistant", parts: [outcome(value)] };
  expect(renderReply(message, zh)).toEqual(chinese ? expect.stringContaining(chinese) : "");
  expect(renderReply(message)).toEqual(english ? expect.stringContaining(english) : "");
  const store = beginTurnAttempt(INITIAL_TURN_STORE, {
    userMessageId: "question", attemptId: 1, prompt: "How did ISA do?", requestContext: {}, turnContext: {}, card: null,
  });
  const settled = settleTurnAttempt(store, {
    attemptId: 1, assistantMessage: message, isAbort: false, isDisconnect: false, isError: value === "failed",
    sawFinish: status === "completed", sawAbort: value === "interrupted",
  });
  expect(settled.store.turns.question.status).toBe(status);
  if (status !== "completed") {
    const record = settled.store.turns.question;
    expect(readTurnOutcome(record.frozenAssistant)).toBe(value);
    const retry = beginTurnAttempt(settled.store, { ...record, attemptId: 2 });
    expect(readTurnOutcome(retry.turns.question.frozenAssistant)).toBeUndefined();
  }
});

it("opens saved performance blocks at the cited return or money window", () => {
  const performance: Evidence = {
    source: "account", tool: "period_performance", evidenceId: "ev_performance",
    arguments: { snapshotId: "synthetic", scope: "isa", start: "2026-01-05", end: "2026-01-09", range: "1W" },
    [blockCitation]: true,
  };
  const twr = { ...performance, arguments: { ...performance.arguments, field: "/data/twr/fraction" } };
  const date = { ...performance, arguments: { ...performance.arguments, field: "/data/window_start" } };
  for (const [evidence, expected] of [
    [twr, { view: "returns", returnFrom: "2026-01-05", returnTo: "2026-01-09", field: "/data/twr/fraction" }],
    [date, { view: "money", moneyFrom: "2026-01-05", moneyTo: "2026-01-09" }],
  ] as const) {
    const href = citationPreview(evidence, "en", zone)?.href;
    expect(href).toBeTruthy();
    const params = new URL(href!, "https://workspace.invalid").searchParams;
    expect(Object.fromEntries(params)).toMatchObject({ ...expected, snapshotId: "synthetic", scope: "isa" });
  }
  expect(citationPreview({ ...twr, [blockCitation]: undefined }, "en", zone)?.href).toBeNull();
  expect(citationPreview(date, "en", zone)?.href).not.toContain("field=");
});
