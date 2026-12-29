import { afterEach, expect, it, vi } from "vitest";
import type { Reading } from "./evidence";
import { fetchReading } from "./reading";
import { withTimeoutSignal } from "../abort";

const sampleReading: Reading = {
  role: "earnings-brief",
  snapshotId: "snap-1",
  version: "1",
  asOf: "2026-01-30T20:00:00Z",
  lines: [{
    section: "summary",
    zh: "测试",
    en: "Test",
    evidence: { source: "financials", tool: "research_earnings", evidenceId: "ev-1", arguments: { ticker: "SYNT" } },
  }],
};

function createControlledStream() {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  let cancelCalls = 0;
  let settleClosed!: () => void;
  const closed = new Promise<void>((resolve) => {
    settleClosed = resolve;
  });
  const stream = new ReadableStream<Uint8Array>({
    start(ctrl) {
      controller = ctrl;
    },
    cancel() {
      cancelCalls += 1;
      settleClosed();
    },
  });
  return {
    stream,
    pushText(text: string) {
      controller.enqueue(encoder.encode(text));
    },
    close() {
      controller.close();
      settleClosed();
    },
    error(err: unknown) {
      controller.error(err);
      settleClosed();
    },
    cancelCalls: () => cancelCalls,
    closed,
  };
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) await Promise.resolve();
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([["assistant_role_unknown", "assistant_role_unknown"], ["untrusted", "assistant_unavailable"]])("handles failed role response %s", async (code, expected) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({detail:{code}}, {status:404})));
  await expect(fetchReading({role:"test",context:{}}, new AbortController().signal)).rejects.toThrow(expected);
});

it.each([
  {
    name: "result",
    line: JSON.stringify({ type: "result", reading: sampleReading }) + "\n",
    assertOutcome: async (promise: Promise<Reading | null>) => expect(await promise).toEqual(sampleReading),
  },
  {
    name: "empty",
    line: JSON.stringify({ type: "empty" }) + "\n",
    assertOutcome: async (promise: Promise<Reading | null>) => expect(await promise).toBeNull(),
  },
  {
    name: "error",
    line: JSON.stringify({ type: "error", code: "provider_rate_limited" }) + "\n",
    assertOutcome: async (promise: Promise<Reading | null>) => expect(promise).rejects.toThrow("provider_rate_limited"),
  },
])("delivers $name immediately before a delayed close without cancelling the stream", async ({ line, assertOutcome }) => {
  vi.useFakeTimers();
  const controlled = createControlledStream();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(controlled.stream, { status: 200 })));

  const onReading = vi.fn();
  const onLines = vi.fn();
  let settled = false;
  const promise = fetchReading({ role: "test", context: {} }, new AbortController().signal, onReading, onLines)
    .finally(() => { settled = true; });

  controlled.pushText(JSON.stringify({ type: "reading" }) + "\n");
  controlled.pushText(JSON.stringify({ type: "lines", lines: sampleReading.lines }) + "\n");
  controlled.pushText(line + JSON.stringify({ type: "error", code: "ignored_trailing" }) + "\n");

  const timer = setTimeout(() => controlled.close(), 120);
  await assertOutcome(promise);
  expect(settled).toBe(true);
  expect(onReading).toHaveBeenCalledTimes(1);
  expect(onLines).toHaveBeenCalledWith(sampleReading.lines);
  expect(controlled.cancelCalls()).toBe(0);

  await vi.advanceTimersByTimeAsync(120);
  clearTimeout(timer);
  await controlled.closed;
  await flushMicrotasks();
  expect(controlled.cancelCalls()).toBe(0);
});

it.each([
  {
    name: "result",
    line: JSON.stringify({ type: "result", reading: sampleReading }) + "\n",
    assertOutcome: async (promise: Promise<Reading | null>) => expect(await promise).toEqual(sampleReading),
  },
  {
    name: "empty",
    line: JSON.stringify({ type: "empty" }) + "\n",
    assertOutcome: async (promise: Promise<Reading | null>) => expect(await promise).toBeNull(),
  },
  {
    name: "error",
    line: JSON.stringify({ type: "error", code: "provider_rate_limited" }) + "\n",
    assertOutcome: async (promise: Promise<Reading | null>) => expect(promise).rejects.toThrow("provider_rate_limited"),
  },
])("keeps $name when the stream disconnects after the terminal line", async ({ line, assertOutcome }) => {
  vi.useFakeTimers();
  const unhandled: unknown[] = [];
  const onUnhandled = (reason: unknown) => unhandled.push(reason);
  process.on("unhandledRejection", onUnhandled);
  try {
    const controlled = createControlledStream();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(controlled.stream, { status: 200 })));

    let settled = false;
    const promise = fetchReading({ role: "test", context: {} }, new AbortController().signal)
      .finally(() => { settled = true; });

    controlled.pushText(line);
    const timer = setTimeout(() => controlled.error(new Error("connection_reset")), 120);
    await assertOutcome(promise);
    expect(settled).toBe(true);

    await vi.advanceTimersByTimeAsync(120);
    clearTimeout(timer);
    await controlled.closed;
    await flushMicrotasks();
    expect(unhandled).toEqual([]);
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
});

it("rejects with assistant_interrupted on EOF before a terminal line", async () => {
  const controlled = createControlledStream();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(controlled.stream, { status: 200 })));

  const promise = fetchReading({ role: "test", context: {} }, new AbortController().signal);
  controlled.pushText(JSON.stringify({ type: "reading" }) + "\n");
  controlled.close();

  await expect(promise).rejects.toThrow("assistant_interrupted");
  await flushMicrotasks();
  expect(controlled.cancelCalls()).toBe(0);
});

it("propagates transport interruption errors before a terminal line", async () => {
  const controlled = createControlledStream();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(controlled.stream, { status: 200 })));

  const promise = fetchReading({ role: "test", context: {} }, new AbortController().signal);
  controlled.pushText(JSON.stringify({ type: "reading" }) + "\n");
  controlled.error(new Error("transport_reset"));

  await expect(promise).rejects.toThrow("transport_reset");
  await flushMicrotasks();
});

it("keeps a draining cached reading cancellable without AbortSignal.any", async () => {
  const controlled = createControlledStream();
  const caller = new AbortController();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(controlled.stream)));
  const original = Object.getOwnPropertyDescriptor(AbortSignal, "any")!;
  Object.defineProperty(AbortSignal, "any", { configurable: true, value: undefined });
  try {
    const pending = withTimeoutSignal(caller.signal, 5_000, signal =>
      fetchReading({role: "earnings-brief", context: {}, cachedOnly: true}, signal));
    controlled.pushText(JSON.stringify({ type: "empty" }) + "\n");
    expect(await pending).toBeNull();
    expect(controlled.cancelCalls()).toBe(0);
    caller.abort();
    await flushMicrotasks();
    expect(controlled.cancelCalls()).toBe(1);
  } finally {
    Object.defineProperty(AbortSignal, "any", original);
    if (!controlled.cancelCalls()) controlled.close();
  }
});

it("cancels the underlying stream on explicit abort before and after a terminal line", async () => {
  const before = createControlledStream();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(before.stream, { status: 200 })));
  const beforeAbort = new AbortController();
  const pending = fetchReading({ role: "test", context: {} }, beforeAbort.signal);
  before.pushText(JSON.stringify({ type: "reading" }) + "\n");
  await flushMicrotasks();
  beforeAbort.abort();
  await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  await before.closed;
  expect(before.cancelCalls()).toBe(1);

  const after = createControlledStream();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(after.stream, { status: 200 })));
  const afterAbort = new AbortController();
  const resolved = fetchReading({ role: "test", context: {} }, afterAbort.signal);
  after.pushText(JSON.stringify({ type: "empty" }) + "\n");
  expect(await resolved).toBeNull();
  expect(after.cancelCalls()).toBe(0);
  afterAbort.abort();
  await after.closed;
  expect(after.cancelCalls()).toBe(1);
});
