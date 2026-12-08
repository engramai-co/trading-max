import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { backendFixture } from "../tests/loading/fixtures";

const ROUNDS = 30;
const P95_BUDGET_MS = 100;

const p95 = (values: number[]) =>
  [...values].sort((a, b) => a - b)[Math.ceil(values.length * 0.95) - 1];

type SyntheticChatController = {
  push: (streamIndex: number, chunks: unknown[], finish?: boolean) => void;
  streamCount: () => number;
};

type SyntheticChatWindow = typeof window & {
  __mxSyntheticChat?: SyntheticChatController;
};

async function installSyntheticChatHarness(page: Page) {
  await page.route("**/api/backend/**", route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/profile")) {
      return route.fulfill({ json: { ...(backendFixture(url) as object), assistantEnabled: true } });
    }
    if (url.pathname.endsWith("/assistant/status")) {
      return route.fulfill({ json: { ready: true, code: null, complexModel: "synthetic-model" } });
    }
    if (url.pathname.endsWith("/conversations")) {
      return route.fulfill({ json: [] });
    }
    if (url.pathname.endsWith("/reading")) {
      return route.fulfill({
        contentType: "application/x-ndjson",
        body: JSON.stringify({ type: "empty" }) + "\n",
      });
    }
    const json = backendFixture(url);
    return route.fulfill({ status: json === undefined ? 404 : 200, json: json ?? {} });
  });
  await page.route("**/api/logos/**", route => route.abort());

  await page.addInitScript(() => {
    const originalFetch = window.fetch.bind(window);
    const encoder = new TextEncoder();
    const streams: Array<{
      controller?: ReadableStreamDefaultController<Uint8Array>;
      pending: Uint8Array[];
      closed: boolean;
    }> = [];

    (window as SyntheticChatWindow).__mxSyntheticChat = {
      streamCount: () => streams.length,
      push: (streamIndex, chunks, finish = false) => {
        const entry = streams[streamIndex];
        if (!entry || entry.closed) return;
        const payload =
          chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("") +
          (finish ? "data: [DONE]\n\n" : "");
        const bytes = encoder.encode(payload);
        if (!entry.controller) {
          entry.pending.push(bytes);
          if (finish) entry.closed = true;
          return;
        }
        try {
          entry.controller.enqueue(bytes);
          if (finish) {
            entry.closed = true;
            entry.controller.close();
          }
        } catch {
          entry.closed = true;
        }
      },
    };

    window.fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), location.href);
      if (!url.pathname.endsWith("/assistant/chat")) return originalFetch(input, init);
      const entry: {
        controller?: ReadableStreamDefaultController<Uint8Array>;
        pending: Uint8Array[];
        closed: boolean;
      } = { pending: [], closed: false };
      streams.push(entry);

      const stream = new ReadableStream<Uint8Array>({
        start(sink) {
          entry.controller = sink;
          for (const bytes of entry.pending) sink.enqueue(bytes);
          entry.pending.length = 0;
          if (entry.closed) sink.close();
        },
        cancel() {
          entry.closed = true;
        },
      });
      init?.signal?.addEventListener(
        "abort",
        () => {
          if (entry.closed) return;
          entry.closed = true;
          try {
            entry.controller?.error(new DOMException("Aborted", "AbortError"));
          } catch {}
        },
        { once: true },
      );

      return Promise.resolve(
        new Response(stream, {
          headers: {
            "content-type": "text/event-stream",
            "x-vercel-ai-ui-message-stream": "v1",
            "x-assistant-snapshot-id": "synthetic-motion",
          },
        }),
      );
    };
  });
}

test.skip(
  !process.env.PLAYWRIGHT_BASE_URL?.startsWith("http://127.0.0.1:"),
  "Requires an isolated web build.",
);

test("measures send, stop, and progress event visual feedback p95 across 30 synthetic rounds", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await installSyntheticChatHarness(page);
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();

  const panel = page.locator("#mx-assistant-panel");
  const input = panel.locator(".mx-assistant-composer textarea");
  await expect(input).toBeVisible();

  const sendSamples: number[] = [];
  const stopSamples: number[] = [];
  const progressSamples: number[] = [];

  for (let round = 0; round < ROUNDS; round++) {
    await input.fill(`Synthetic latency round ${round + 1}`);
    const streamIndex = await page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount());

    const sendMs = await page.evaluate(async () => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const sendButton = host.querySelector<HTMLButtonElement>(".mx-assistant-send")!;
      const ready = () =>
        Boolean(host.querySelector("[data-assistant-stop]")) &&
        Boolean(host.querySelector('[data-assistant-status][data-turn-phase="thinking"]'));

      return await new Promise<number>(resolve => {
        const started = performance.now();
        const finish = () => requestAnimationFrame(() => resolve(performance.now() - started));
        const observer = new MutationObserver(() => {
          if (!ready()) return;
          observer.disconnect();
          finish();
        });
        observer.observe(host, { childList: true, subtree: true, attributes: true });
        sendButton.click();
        if (ready()) {
          observer.disconnect();
          finish();
        }
      });
    });
    sendSamples.push(sendMs);

    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBeGreaterThan(streamIndex);

    const toolStartMs = await page.evaluate(
      async ({ idx, callId, msgId }) => {
        const host = document.querySelector("#mx-assistant-panel")!;
        const ready = () =>
          Boolean(host.querySelector('[data-assistant-status][data-turn-phase="tool"]')) &&
          Boolean(host.querySelector('.mx-assistant-work [data-step-status="running"]'));

        return await new Promise<number>(resolve => {
          const started = performance.now();
          const finish = () => requestAnimationFrame(() => resolve(performance.now() - started));
          const observer = new MutationObserver(() => {
            if (!ready()) return;
            observer.disconnect();
            finish();
          });
          observer.observe(host, { childList: true, subtree: true, attributes: true });
          (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
            { type: "start", messageId: msgId },
            { type: "start-step" },
            {
              type: "tool-input-available",
              toolCallId: callId,
              toolName: "period_performance",
              input: { args: { scope: "isa", range: "3M" } },
            },
          ]);
          if (ready()) {
            observer.disconnect();
            finish();
          }
        });
      },
      { idx: streamIndex, callId: `call_${round}`, msgId: `msg_${round}` },
    );
    progressSamples.push(toolStartMs);

    const verifyingMs = await page.evaluate(
      async ({ idx, callId }) => {
        const host = document.querySelector("#mx-assistant-panel")!;
        const ready = () =>
          Boolean(host.querySelector('[data-assistant-status][data-turn-phase="verifying"]')) &&
          Boolean(host.querySelector('.mx-assistant-work [data-step-status="complete"]'));

        return await new Promise<number>(resolve => {
          const started = performance.now();
          const finish = () => requestAnimationFrame(() => resolve(performance.now() - started));
          const observer = new MutationObserver(() => {
            if (!ready()) return;
            observer.disconnect();
            finish();
          });
          observer.observe(host, { childList: true, subtree: true, attributes: true });
          (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
            {
              type: "tool-output-available",
              toolCallId: callId,
              output: {
                evidence_id: "ev_period",
                status: "ok",
                scope: "isa",
                data: {
                  period_pnl_gbp: 21.5,
                  window_start: "2026-11-12",
                  window_end: "2026-11-13",
                },
              },
            },
          ]);
          if (ready()) {
            observer.disconnect();
            finish();
          }
        });
      },
      { idx: streamIndex, callId: `call_${round}` },
    );
    progressSamples.push(verifyingMs);

    const stopMs = await page.evaluate(async () => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const stopButton = host.querySelector<HTMLButtonElement>("[data-assistant-stop]")!;
      const ready = () =>
        !host.querySelector("[data-assistant-stop]") &&
        Boolean(host.querySelector('.mx-turn-assistant[data-turn-status="stopped"]'));

      return await new Promise<number>(resolve => {
        const started = performance.now();
        const finish = () => requestAnimationFrame(() => resolve(performance.now() - started));
        const observer = new MutationObserver(() => {
          if (!ready()) return;
          observer.disconnect();
          finish();
        });
        observer.observe(host, { childList: true, subtree: true, attributes: true });
        stopButton.click();
        if (ready()) {
          observer.disconnect();
          finish();
        }
      });
    });
    stopSamples.push(stopMs);

    const newConversation = panel.getByRole("button", { name: "新对话", exact: true });
    await expect(newConversation).toBeEnabled();
    await newConversation.click();
  }

  const summary = {
    rounds: ROUNDS,
    p95: {
      sendMs: p95(sendSamples),
      stopMs: p95(stopSamples),
      progressMs: p95(progressSamples),
    },
  };
  console.log(JSON.stringify(summary));

  expect(summary.p95.sendMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.stopMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.progressMs).toBeLessThanOrEqual(P95_BUDGET_MS);
});

test("renders phases, recovery status, retry focus handoff, and reduced-motion static states", async ({
  page,
}) => {
  await installSyntheticChatHarness(page);
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();

  const panel = page.locator("#mx-assistant-panel");
  const input = panel.locator(".mx-assistant-composer textarea");
  await input.fill("检查 ISA 区间收益");
  await input.press("Enter");

  const status = panel.locator("[data-assistant-status]");
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");
  await expect(status).toContainText("思考中…");

  await expect.poll(() =>
    page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
  ).toBe(1);

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
      { type: "start", messageId: "a_rec" },
      { type: "start-step" },
      {
        type: "tool-input-available",
        toolCallId: "t_fail",
        toolName: "period_performance",
        input: { args: { scope: "isa", range: "3M" } },
      },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "tool");
  await expect(status).toContainText("核对区间收益…");
  await expect(panel.locator('.mx-assistant-work [data-step-status="running"] [data-slot="ai-shimmer"]')).toBeVisible();

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
      { type: "tool-output-error", toolCallId: "t_fail", errorText: "transient_error" },
      {
        type: "tool-input-available",
        toolCallId: "t_ok",
        toolName: "period_performance",
        input: { args: { scope: "isa", range: "3M" } },
      },
      {
        type: "tool-output-available",
        toolCallId: "t_ok",
        output: {
          evidence_id: "ev_period",
          status: "ok",
          scope: "isa",
          data: {
            period_pnl_gbp: 21.5,
            window_start: "2026-11-12",
            window_end: "2026-11-13",
          },
        },
      },
    ]);
  });
  await expect(panel.locator('.mx-assistant-work [data-step-status="failed"]')).toContainText("失败");
  await expect(panel.locator('.mx-assistant-work [data-step-status="recovered"]')).toContainText("已恢复");
  await expect(status).toHaveAttribute("data-turn-phase", "verifying");
  await expect(status).toContainText("核对来源…");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(
      0,
      [
        { type: "text-start", id: "txt1" },
        {
          type: "text-delta",
          id: "txt1",
          delta: "{{/data/period_pnl_gbp}} [ev_period]\n{{cash-flows}} [inference]",
        },
        { type: "text-end", id: "txt1" },
        { type: "finish-step" },
        { type: "finish", finishReason: "stop" },
      ],
      true,
    );
  });

  const answer = panel.locator('.mx-assistant-answer[data-answer-enter="true"]');
  await expect(answer).toBeVisible();
  await expect(answer).toContainText("本期净盈亏 £21.50");

  const turnArticle = panel.locator(".mx-turn-assistant").first();
  const heightBeforeRetry = (await turnArticle.boundingBox())!.height;

  await panel.getByRole("button", { name: "重试", exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(status).toBeVisible();
  await expect(status).toBeFocused();
  const heightDuringRetry = (await turnArticle.boundingBox())!.height;
  expect(heightDuringRetry).toBeGreaterThanOrEqual(heightBeforeRetry - 1);

  await page.emulateMedia({ reducedMotion: "reduce" });
  const reducedMotionAnimations = await status.evaluate(node => {
    const shimmer = node.querySelector<HTMLElement>('[data-slot="ai-shimmer"]');
    return shimmer ? getComputedStyle(shimmer).animationName : "";
  });
  expect(reducedMotionAnimations).toBe("none");
  await expect(status).toContainText("思考中…");

  await panel.getByRole("button", { name: "停止", exact: true }).click();
  expect((await new AxeBuilder({ page }).include("#mx-assistant-panel").analyze()).violations).toEqual([]);
});
