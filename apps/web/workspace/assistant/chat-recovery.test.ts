import type { UIMessage } from "ai";
import { afterEach, expect, it, vi } from "vitest";
import { TurnTrackingTransport } from "./sidebar";
import { turnStatusText } from "./turn-state";

const failed: UIMessage = { role: "user", id: "local", parts: [{ type: "text", text: "Earlier question" }] };
const question: UIMessage = { role: "user", id: "u1", parts: [{ type: "text", text: "Question" }] };
const answer: UIMessage = {
  role: "assistant", id: "a1", parts: [{ type: "data-turn-outcome", data: { outcome: "answered" } }],
};
const later = { ...question, id: "u2" };

function retry(code = "assistant_request_completed") {
  const transport = new TurnTrackingTransport(vi.fn(), vi.fn(), vi.fn());
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json({ detail: { code } }, { status: 409 }));
  transport.startAttempt({
    id: 2, userMessageId: "u1", sawFinish: false, sawAbort: false, draftRevision: 0,
    stopped: false, requestContext: {},
  });
  const send = () => transport.sendMessages({
    chatId: "c1", trigger: "submit-message", messageId: "u1", messages: [failed, question],
    abortSignal: new AbortController().signal, body: { requestId: "first" },
  });
  return { transport, fetch, send };
}

afterEach(() => vi.restoreAllMocks());

it("keeps local failed prompts and later saved turns when recovering a completed request", async () => {
  const { transport, fetch, send } = retry();
  const saved = { ...question, metadata: { turnContext: { page: "analytics", snapshotId: "original" } } };
  fetch.mockResolvedValueOnce(Response.json({ id: "c1", messages: [saved, answer, later] }));
  const stream = await send();
  expect((await stream.getReader().read()).done).toBe(true);
  expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toMatchObject({ requestId: "first", messages: [question] });
  expect(fetch.mock.calls[1][0]).toBe("/api/backend/assistant/conversations/c1");
  const attempt = transport.finishAttempt();
  expect(attempt?.recoveredMessages).toEqual([failed, saved, answer, later]);
  expect(attempt?.snapshotId).toBe("original");
});

it.each([
  ["unavailable", new Response(null, { status: 503 })],
  ["missing", Response.json({ messages: [later] })],
  ["edited", Response.json({ messages: [{ ...question, parts: failed.parts }, answer] })],
] as const)("reports %s history without treating the completed request as busy", async (_, response) => {
  const { transport, fetch, send } = retry();
  fetch.mockResolvedValueOnce(response);
  await send().catch(error => transport.recordError(error.message));
  const attempt = transport.finishAttempt();
  expect(attempt?.recoveredMessages).toBeUndefined();
  expect(attempt?.errorCode).toBe("assistant_history_unavailable");
  expect(turnStatusText("failed", attempt?.errorCode, false, (_, en) => en)).toBe("Could not load the saved reply.");
});

it("does not read history for a busy conversation", async () => {
  const { fetch, send } = retry("assistant_busy");
  await expect(send()).rejects.toThrow("assistant_busy");
  expect(fetch).toHaveBeenCalledTimes(1);
});
