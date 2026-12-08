import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { backendFixture } from "../tests/loading/fixtures";

const ROUNDS = 30;
const P95_BUDGET_MS = 100;
const SAMPLE_TIMEOUT_MS = 5000;

const p95 = (values: number[]) =>
  [...values].sort((a, b) => a - b)[Math.ceil(values.length * 0.95) - 1];

type SyntheticChatController = {
  push: (streamIndex: number, chunks: unknown[], finish?: boolean) => void;
  streamCount: () => number;
};

type SyntheticChatWindow = typeof window & {
  __mxSyntheticChat?: SyntheticChatController;
  __mxLatencyPromise?: Promise<number>;
  __mxFrameProbe?: {
    stop: () => Promise<{
      sameBodyNode: boolean;
      heightBefore: number;
      heightAfter: number;
      frameCount: number;
      maxUserShiftPx: number;
      maxTurnTopShiftPx: number;
      maxLowerAnchorShiftPx: number;
    }>;
  };
};

async function installSyntheticChatHarness(
  page: Page,
  savedConversations?: {
    list: Array<{ id: string; title: string; updatedAt?: string }>;
    byId: Record<string, { id: string; messages: unknown[] }>;
  },
) {
  await page.route("**/api/backend/**", route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/profile")) {
      return route.fulfill({ json: { ...(backendFixture(url) as object), assistantEnabled: true } });
    }
    if (url.pathname.endsWith("/assistant/status")) {
      return route.fulfill({ json: { ready: true, code: null, complexModel: "synthetic-model" } });
    }
    if (url.pathname.endsWith("/conversations")) {
      return route.fulfill({ json: savedConversations?.list ?? [] });
    }
    const conversationMatch = /\/assistant\/conversations\/([^/]+)$/.exec(url.pathname);
    if (conversationMatch && savedConversations?.byId[conversationMatch[1]]) {
      return route.fulfill({ json: savedConversations.byId[conversationMatch[1]] });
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

async function armClickLatencyProbe(
  page: Page,
  params: {
    buttonSelector: string;
    phase: "send" | "stop";
    round: number;
    timeoutMs: number;
  },
) {
  await page.evaluate(({ buttonSelector, phase, round, timeoutMs }) => {
    const host = document.querySelector("#mx-assistant-panel")!;
    const button = host.querySelector<HTMLButtonElement>(buttonSelector);
    if (!button || button.disabled) {
      throw new Error(`Expected enabled control ${buttonSelector} (round ${round + 1}, phase ${phase})`);
    }
    const isPaintedAndInViewport = (el: Element | null, clipHost?: Element | null) => {
      if (!(el instanceof HTMLElement) || !el.isConnected) return false;
      const style = getComputedStyle(el);
      if (style.display === "none" || style.visibility !== "visible") return false;
      if (Number.parseFloat(style.opacity) <= 0) return false;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return false;
      if (rect.bottom <= 0 || rect.top >= window.innerHeight || rect.right <= 0 || rect.left >= window.innerWidth) {
        return false;
      }
      if (clipHost) {
        const clip = clipHost.getBoundingClientRect();
        if (rect.bottom <= clip.top || rect.top >= clip.bottom) return false;
      }
      return true;
    };
    const isReady = () => {
      const scroller = host.querySelector(".mx-assistant-transcript");
      if (phase === "send") {
        return (
          isPaintedAndInViewport(host.querySelector("[data-assistant-stop]"), host) &&
          isPaintedAndInViewport(
            host.querySelector('[data-assistant-status][data-turn-phase="thinking"]'),
            scroller,
          )
        );
      }
      return (
        !host.querySelector("[data-assistant-stop]") &&
        isPaintedAndInViewport(host.querySelector('.mx-turn-assistant[data-turn-status="stopped"]'), scroller)
      );
    };

    (window as SyntheticChatWindow).__mxLatencyPromise = new Promise<number>((resolve, reject) => {
      let settled = false;
      let observer: MutationObserver | null = null;
      const timer = window.setTimeout(() => {
        if (settled) return;
        settled = true;
        observer?.disconnect();
        reject(new Error(`Latency sample timed out after ${timeoutMs}ms (round ${round + 1}, phase ${phase})`));
      }, timeoutMs);

      const confirmPaintedAcrossTwoFrames = (started: number) => {
        requestAnimationFrame(() => {
          if (settled) return;
          if (!isReady()) {
            confirmPaintedAcrossTwoFrames(started);
            return;
          }
          requestAnimationFrame(() => {
            if (settled) return;
            if (!isReady()) {
              confirmPaintedAcrossTwoFrames(started);
              return;
            }
            settled = true;
            window.clearTimeout(timer);
            observer?.disconnect();
            resolve(performance.now() - started);
          });
        });
      };

      const onClick = () => {
        const started = performance.now();
        let waitingPaint = false;
        const triggerConfirm = () => {
          if (waitingPaint || settled) return;
          waitingPaint = true;
          confirmPaintedAcrossTwoFrames(started);
        };
        observer = new MutationObserver(() => {
          if (isReady()) triggerConfirm();
        });
        observer.observe(host, { childList: true, subtree: true, attributes: true });
        if (isReady()) triggerConfirm();
      };

      button.addEventListener("click", onClick, { capture: true, once: true });
    });
  }, params);
}

async function measureStreamPhaseLatency(
  page: Page,
  params: {
    streamIndex: number;
    chunks: unknown[];
    phase: "toolStart" | "verifying";
    round: number;
    timeoutMs: number;
  },
): Promise<number> {
  return await page.evaluate(async ({ streamIndex, chunks, phase, round, timeoutMs }) => {
    const host = document.querySelector("#mx-assistant-panel")!;
    const scroller = host.querySelector(".mx-assistant-transcript");
    const isPaintedAndInViewport = (el: Element | null, clipHost?: Element | null) => {
      if (!(el instanceof HTMLElement) || !el.isConnected) return false;
      const style = getComputedStyle(el);
      if (style.display === "none" || style.visibility !== "visible") return false;
      if (Number.parseFloat(style.opacity) <= 0) return false;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return false;
      if (rect.bottom <= 0 || rect.top >= window.innerHeight || rect.right <= 0 || rect.left >= window.innerWidth) {
        return false;
      }
      if (clipHost) {
        const clip = clipHost.getBoundingClientRect();
        if (rect.bottom <= clip.top || rect.top >= clip.bottom) return false;
      }
      return true;
    };
    const domMatched = () => {
      if (phase === "toolStart") {
        return (
          Boolean(host.querySelector('[data-assistant-status][data-turn-phase="tool"]')) &&
          Boolean(host.querySelector('.mx-assistant-work [data-step-status="running"]'))
        );
      }
      return (
        Boolean(host.querySelector('[data-assistant-status][data-turn-phase="verifying"]')) &&
        Boolean(host.querySelector('.mx-assistant-work [data-step-status="complete"]'))
      );
    };
    const paintedVisible = () => {
      if (phase === "toolStart") {
        return (
          isPaintedAndInViewport(
            host.querySelector('[data-assistant-status][data-turn-phase="tool"]'),
            scroller,
          ) &&
          isPaintedAndInViewport(host.querySelector('.mx-assistant-work [data-step-status="running"]'), scroller)
        );
      }
      return (
        isPaintedAndInViewport(
          host.querySelector('[data-assistant-status][data-turn-phase="verifying"]'),
          scroller,
        ) &&
        isPaintedAndInViewport(host.querySelector('.mx-assistant-work [data-step-status="complete"]'), scroller)
      );
    };

    return await new Promise<number>((resolve, reject) => {
      let settled = false;
      let waitingPaint = false;
      const started = performance.now();
      const timer = window.setTimeout(() => {
        if (settled) return;
        settled = true;
        observer.disconnect();
        reject(new Error(`Latency sample timed out after ${timeoutMs}ms (round ${round + 1}, phase ${phase})`));
      }, timeoutMs);

      const confirmPaintedAcrossTwoFrames = () => {
        requestAnimationFrame(() => {
          if (settled) return;
          if (!paintedVisible()) {
            confirmPaintedAcrossTwoFrames();
            return;
          }
          requestAnimationFrame(() => {
            if (settled) return;
            if (!paintedVisible()) {
              confirmPaintedAcrossTwoFrames();
              return;
            }
            settled = true;
            window.clearTimeout(timer);
            observer.disconnect();
            resolve(performance.now() - started);
          });
        });
      };

      const check = () => {
        if (waitingPaint || settled) return;
        if (!domMatched()) return;
        waitingPaint = true;
        confirmPaintedAcrossTwoFrames();
      };

      const observer = new MutationObserver(check);
      observer.observe(host, { childList: true, subtree: true, attributes: true });
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(streamIndex, chunks);
      check();
    });
  }, params);
}

test.skip(
  !process.env.PLAYWRIGHT_BASE_URL?.startsWith("http://127.0.0.1:"),
  "Requires an isolated web build.",
);

test("measures send, stop, toolStart, and verifying visual feedback p95 separately across 30 synthetic rounds", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await installSyntheticChatHarness(page);
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();

  const panel = page.locator("#mx-assistant-panel");
  const input = panel.locator(".mx-assistant-composer textarea");
  const sendButton = panel.locator(".mx-assistant-send");
  await expect(input).toBeVisible();

  const sendSamples: number[] = [];
  const stopSamples: number[] = [];
  const toolStartSamples: number[] = [];
  const verifyingSamples: number[] = [];

  for (let round = 0; round < ROUNDS; round++) {
    await input.fill(`Synthetic latency round ${round + 1}`);
    await expect(sendButton).toBeEnabled();
    const streamIndex = await page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount());

    await armClickLatencyProbe(page, {
      buttonSelector: ".mx-assistant-send",
      phase: "send",
      round,
      timeoutMs: SAMPLE_TIMEOUT_MS,
    });
    await sendButton.click();
    const sendMs = await page.evaluate(() => (window as SyntheticChatWindow).__mxLatencyPromise!);
    sendSamples.push(sendMs);

    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBeGreaterThan(streamIndex);

    const toolStartMs = await measureStreamPhaseLatency(page, {
      streamIndex,
      round,
      phase: "toolStart",
      timeoutMs: SAMPLE_TIMEOUT_MS,
      chunks: [
        { type: "start", messageId: `msg_${round}` },
        { type: "start-step" },
        {
          type: "tool-input-available",
          toolCallId: `call_${round}`,
          toolName: "period_performance",
          input: { args: { scope: "isa", range: "3M" } },
        },
      ],
    });
    toolStartSamples.push(toolStartMs);

    await page.evaluate(
      ({ idx, callId }) => {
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
          { type: "finish-step" },
        ]);
      },
      { idx: streamIndex, callId: `call_${round}` },
    );
    await expect(panel.locator("[data-assistant-status]")).toHaveAttribute("data-turn-phase", "thinking");

    const verifyingMs = await measureStreamPhaseLatency(page, {
      streamIndex,
      round,
      phase: "verifying",
      timeoutMs: SAMPLE_TIMEOUT_MS,
      chunks: [
        { type: "start-step" },
        { type: "text-start", id: `txt_${round}` },
      ],
    });
    verifyingSamples.push(verifyingMs);

    const stopButton = panel.locator("[data-assistant-stop]");
    await expect(stopButton).toBeEnabled();
    await armClickLatencyProbe(page, {
      buttonSelector: "[data-assistant-stop]",
      phase: "stop",
      round,
      timeoutMs: SAMPLE_TIMEOUT_MS,
    });
    await stopButton.click();
    const stopMs = await page.evaluate(() => (window as SyntheticChatWindow).__mxLatencyPromise!);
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
      toolStartMs: p95(toolStartSamples),
      verifyingMs: p95(verifyingSamples),
    },
  };
  console.log(JSON.stringify(summary));

  expect(summary.p95.sendMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.stopMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.toolStartMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.verifyingMs).toBeLessThanOrEqual(P95_BUDGET_MS);
});

for (const rootFontSize of ["125%", "200%"] as const) {
  test(`keeps persistent turn container and stable visible anchor frame-by-frame across completion at ${rootFontSize} font`, async ({
    page,
  }) => {
    await installSyntheticChatHarness(page);
    await page.goto("/analytics?scope=isa&range=3M");
    await page.locator("html").evaluate((node, size) => {
      node.style.fontSize = size;
    }, rootFontSize);
    await page.locator("[data-assistant-trigger]").click();

    const panel = page.locator("#mx-assistant-panel");
    const input = panel.locator(".mx-assistant-composer textarea");
    await expect(input).toBeVisible();

    await input.fill("查看多工具长答案在完成时的位置稳定性");
    await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
    await panel.locator(".mx-assistant-send").click();

    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(1);

    await page.evaluate(() => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
        { type: "start", messageId: "a_long" },
        { type: "start-step" },
        {
          type: "tool-input-available",
          toolCallId: "t_ov",
          toolName: "portfolio_overview",
          input: { args: { scope: "isa" } },
        },
        {
          type: "tool-input-available",
          toolCallId: "t_pp",
          toolName: "period_performance",
          input: { args: { scope: "isa", range: "3M" } },
        },
        {
          type: "tool-input-available",
          toolCallId: "t_bm",
          toolName: "compare_benchmarks",
          input: { args: { scope: "isa", benchmark: "VOO", range: "3M" } },
        },
        {
          type: "tool-output-available",
          toolCallId: "t_ov",
          output: {
            evidence_id: "ev_ov",
            status: "ok",
            scope: "isa",
            data: { total_value_gbp: 12345.67, cash_gbp: 456.78 },
          },
        },
        {
          type: "tool-output-available",
          toolCallId: "t_pp",
          output: {
            evidence_id: "ev_pp",
            status: "ok",
            scope: "isa",
            data: {
              period_pnl_gbp: 215.4,
              window_start: "2026-10-01",
              window_end: "2026-12-01",
            },
          },
        },
        {
          type: "tool-output-available",
          toolCallId: "t_bm",
          output: {
            evidence_id: "ev_bm",
            status: "ok",
            scope: "isa",
            snapshot_id: "synthetic-motion",
            bound_arguments: {
              scope: "isa",
              benchmark: "VOO",
              range: "3M",
              snapshotId: "synthetic-motion",
            },
            data: {
              portfolio_twr_fraction: 0.0425,
              start: "2026-10-01",
              end: "2026-12-01",
            },
          },
        },
        { type: "finish-step" },
        { type: "start-step" },
        { type: "text-start", id: "txt_long" },
      ]);
    });

    await expect(panel.locator('[data-assistant-status][data-turn-phase="verifying"]')).toBeVisible();
    await expect(panel.locator('.mx-assistant-work [data-step-status="complete"]')).toHaveCount(3);

    await page.evaluate(() => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const userTurn = host.querySelector<HTMLElement>(".mx-turn-user")!;
      const turnBody = host.querySelector<HTMLElement>("[data-turn-body]")!;
      const initialUserTop = userTurn.getBoundingClientRect().top;
      const initialTurnTop = turnBody.getBoundingClientRect().top;
      const heightBefore = turnBody.getBoundingClientRect().height;
      let maxUserShiftPx = 0;
      let maxTurnTopShiftPx = 0;
      let frameCount = 0;
      let active = true;

      const sample = () => {
        frameCount += 1;
        const currentBody = host.querySelector<HTMLElement>("[data-turn-body]");
        const userShift = Math.abs(userTurn.getBoundingClientRect().top - initialUserTop);
        const turnShift = currentBody
          ? Math.abs(currentBody.getBoundingClientRect().top - initialTurnTop)
          : Infinity;
        if (userShift > maxUserShiftPx) maxUserShiftPx = userShift;
        if (turnShift > maxTurnTopShiftPx) maxTurnTopShiftPx = turnShift;
        if (active) requestAnimationFrame(sample);
      };
      requestAnimationFrame(sample);

      (window as SyntheticChatWindow).__mxFrameProbe = {
        stop: async () => {
          await new Promise<void>(resolve => window.setTimeout(resolve, 260));
          active = false;
          await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
          const finalBody = host.querySelector<HTMLElement>("[data-turn-body]");
          return {
            sameBodyNode: finalBody === turnBody,
            heightBefore,
            heightAfter: finalBody ? finalBody.getBoundingClientRect().height : 0,
            frameCount,
            maxUserShiftPx,
            maxTurnTopShiftPx,
            maxLowerAnchorShiftPx: 0,
          };
        },
      };
    });

    await page.evaluate(() => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        0,
        [
          {
            type: "text-delta",
            id: "txt_long",
            delta:
              "{{/data/total_value_gbp}} [ev_ov]\n" +
              "{{/data/period_pnl_gbp}} [ev_pp]\n" +
              "{{/data/portfolio_twr_fraction}} [ev_bm]\n" +
              "{{benchmark}} [inference]",
          },
          { type: "text-end", id: "txt_long" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    });

    await expect(panel.locator('.mx-assistant-answer[data-answer-enter="true"] .mx-reading-line')).toHaveCount(4);
    const normalProbe = await page.evaluate(() => (window as SyntheticChatWindow).__mxFrameProbe!.stop());
    expect(normalProbe.sameBodyNode).toBe(true);
    expect(normalProbe.frameCount).toBeGreaterThanOrEqual(4);
    expect(normalProbe.heightAfter).toBeGreaterThanOrEqual(normalProbe.heightBefore - 1);
    expect(normalProbe.maxUserShiftPx).toBeLessThanOrEqual(1);
    expect(normalProbe.maxTurnTopShiftPx).toBeLessThanOrEqual(1);

    await input.fill("第二回合作为下方锚点");
    await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
    await panel.locator(".mx-assistant-send").click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(2);
    await page.evaluate(() => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        1,
        [
          { type: "start", messageId: "a_second" },
          { type: "start-step" },
          {
            type: "tool-input-available",
            toolCallId: "t_s2",
            toolName: "period_performance",
            input: { args: { scope: "isa", range: "3M" } },
          },
          {
            type: "tool-output-available",
            toolCallId: "t_s2",
            output: {
              evidence_id: "ev_s2",
              status: "ok",
              scope: "isa",
              data: { period_pnl_gbp: 21.5, window_start: "2026-11-12", window_end: "2026-11-13" },
            },
          },
          { type: "finish-step" },
          { type: "start-step" },
          { type: "text-start", id: "txt_s2" },
          {
            type: "text-delta",
            id: "txt_s2",
            delta: "{{/data/period_pnl_gbp}} [ev_s2]\n{{cash-flows}} [inference]",
          },
          { type: "text-end", id: "txt_s2" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    });
    await expect(panel.locator(".mx-turn-assistant")).toHaveCount(2);

    const firstTurn = panel.locator(".mx-turn-assistant").first();
    await firstTurn.getByRole("button", { name: "重试", exact: true }).click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(3);

    await page.evaluate(() => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const exchanges = host.querySelectorAll<HTMLElement>("[data-exchange-id]");
      const turn1Body = exchanges[0].querySelector<HTMLElement>("[data-turn-body]")!;
      const lowerAnchor = exchanges[1];
      const initialLowerTop = lowerAnchor.getBoundingClientRect().top;
      const heightBefore = turn1Body.getBoundingClientRect().height;
      let maxLowerAnchorShiftPx = 0;
      let frameCount = 0;
      let active = true;

      const sample = () => {
        frameCount += 1;
        const shift = Math.abs(lowerAnchor.getBoundingClientRect().top - initialLowerTop);
        if (shift > maxLowerAnchorShiftPx) maxLowerAnchorShiftPx = shift;
        if (active) requestAnimationFrame(sample);
      };
      requestAnimationFrame(sample);

      (window as SyntheticChatWindow).__mxFrameProbe = {
        stop: async () => {
          await new Promise<void>(resolve => window.setTimeout(resolve, 260));
          active = false;
          await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
          const finalBody = exchanges[0].querySelector<HTMLElement>("[data-turn-body]");
          return {
            sameBodyNode: finalBody === turn1Body,
            heightBefore,
            heightAfter: finalBody ? finalBody.getBoundingClientRect().height : 0,
            frameCount,
            maxUserShiftPx: 0,
            maxTurnTopShiftPx: 0,
            maxLowerAnchorShiftPx,
          };
        },
      };
    });

    await page.evaluate(() => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        2,
        [
          { type: "start", messageId: "a_retry_short" },
          { type: "start-step" },
          {
            type: "tool-input-available",
            toolCallId: "t_r1",
            toolName: "period_performance",
            input: { args: { scope: "isa", range: "3M" } },
          },
          {
            type: "tool-output-available",
            toolCallId: "t_r1",
            output: {
              evidence_id: "ev_r1",
              status: "ok",
              scope: "isa",
              data: { period_pnl_gbp: 21.5, window_start: "2026-11-12", window_end: "2026-11-13" },
            },
          },
          { type: "finish-step" },
          { type: "start-step" },
          { type: "text-start", id: "txt_r1" },
          {
            type: "text-delta",
            id: "txt_r1",
            delta: "{{/data/period_pnl_gbp}} [ev_r1]\n{{cash-flows}} [inference]",
          },
          { type: "text-end", id: "txt_r1" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    });

    await expect(firstTurn).toHaveAttribute("data-turn-status", "completed");
    const retryProbe = await page.evaluate(() => (window as SyntheticChatWindow).__mxFrameProbe!.stop());
    expect(retryProbe.sameBodyNode).toBe(true);
    expect(retryProbe.heightAfter).toBeGreaterThanOrEqual(retryProbe.heightBefore - 1);
    expect(retryProbe.maxLowerAnchorShiftPx).toBeLessThanOrEqual(1);
  });
}

test("verifies separated retry phases, selective recovery, unverified failed steps, interrupted history, compositor shimmer, and visible scrolled retry focus", async ({
  page,
}) => {
  await installSyntheticChatHarness(page, {
    list: [{ id: "interrupted_conv", title: "Interrupted history turn" }],
    byId: {
      interrupted_conv: {
        id: "interrupted_conv",
        messages: [
          { id: "u_hist", role: "user", parts: [{ type: "text", text: "历史中被中断的查询" }] },
          {
            id: "a_hist",
            role: "assistant",
            parts: [
              {
                type: "tool-period_performance",
                toolCallId: "c_hist_int",
                state: "output-available",
                input: { scope: "isa" },
                output: "Interrupted",
                providerExecuted: false,
                callProviderMetadata: { pydantic_ai: { outcome: "interrupted" } },
              },
              {
                type: "text",
                text: "{{cash-flows}} [inference]\n{{other-drivers}} [inference]",
              },
            ],
          },
        ],
      },
    },
  });
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();

  const panel = page.locator("#mx-assistant-panel");
  const input = panel.locator(".mx-assistant-composer textarea");
  await input.fill("检查 AAA 与 BBB 的研究资料");
  await input.press("Enter");

  const status = panel.locator("[data-assistant-status]");
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");

  const shimmerCheck = await status.evaluate(node => {
    const host = node.querySelector<HTMLElement>('[data-slot="ai-shimmer"]');
    const layer = node.querySelector<HTMLElement>('[data-slot="ai-shimmer-layer"]');
    const anim = layer?.getAnimations()[0];
    const effect = anim?.effect as KeyframeEffect | null;
    const keyframes = effect?.getKeyframes?.() ?? [];
    return {
      hostAnimation: host ? getComputedStyle(host).animationName : "",
      layerAnimation: layer ? getComputedStyle(layer).animationName : "",
      keyframeKeys: [...new Set(keyframes.flatMap(frame => Object.keys(frame)))],
    };
  });
  expect(shimmerCheck.hostAnimation).toBe("none");
  expect(shimmerCheck.layerAnimation).toBe("mx-assistant-shimmer");
  expect(shimmerCheck.keyframeKeys).toContain("transform");
  expect(shimmerCheck.keyframeKeys).not.toContain("backgroundPosition");

  await expect.poll(() =>
    page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
  ).toBe(1);

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
      { type: "start", messageId: "a_rec" },
      { type: "start-step" },
      {
        type: "tool-input-available",
        toolCallId: "t_aaa_fail",
        toolName: "read_research_lens",
        input: { args: { ticker: "AAA", lens: "options" } },
      },
      {
        type: "tool-input-available",
        toolCallId: "t_bbb_ok",
        toolName: "read_research_lens",
        input: { args: { ticker: "BBB", lens: "overview" } },
      },
      {
        type: "tool-output-available",
        toolCallId: "t_bbb_ok",
        output: { status: "ok", evidence_id: "ev_bbb", data: { ticker: "BBB" } },
      },
      { type: "tool-output-error", toolCallId: "t_aaa_fail", errorText: "lens_unavailable" },
      { type: "finish-step" },
    ]);
  });

  await expect(panel.locator('.mx-assistant-work [data-step-status="failed"]')).toContainText("失败");
  await expect(panel.locator('.mx-assistant-work [data-step-status="complete"]')).toContainText("已完成");
  await expect(panel.locator('.mx-assistant-work [data-step-status="recovered"]')).toHaveCount(0);
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
      { type: "start-step" },
      {
        type: "tool-input-available",
        toolCallId: "t_aaa_retry",
        toolName: "read_research_lens",
        input: { args: { ticker: "AAA", lens: "technical" } },
      },
      {
        type: "tool-output-available",
        toolCallId: "t_aaa_retry",
        output: { status: "ok", evidence_id: "ev_aaa", data: { ticker: "AAA" } },
      },
      { type: "finish-step" },
    ]);
  });

  await expect(panel.locator('.mx-assistant-work [data-step-status="recovered"]')).toContainText("已恢复");
  await expect(panel.locator('.mx-assistant-work [data-step-status="complete"]')).toHaveCount(1);
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(
      0,
      [
        { type: "start-step" },
        { type: "text-start", id: "txt_unverified" },
        { type: "text-delta", id: "txt_unverified", delta: "Unverified synthetic claim [ev_missing]" },
        { type: "text-end", id: "txt_unverified" },
        { type: "finish-step" },
        { type: "finish", finishReason: "stop" },
      ],
      true,
    );
  });

  const firstTurn = panel.locator(".mx-turn-assistant").first();
  await expect(firstTurn).toHaveAttribute("data-turn-status", "failed");
  await expect(firstTurn).toContainText("无法核实这次回复。");
  await expect(panel).not.toContainText("Unverified synthetic claim");
  const unverifiedDisclosure = firstTurn.locator("details.mx-assistant-steps");
  await expect(unverifiedDisclosure).toBeVisible();
  await unverifiedDisclosure.locator("summary").click();
  await expect(unverifiedDisclosure.locator('[data-step-status="failed"]')).toContainText("失败");
  await expect(unverifiedDisclosure.locator('[data-step-status="recovered"]')).toContainText("已恢复");

  for (let i = 1; i <= 6; i++) {
    await input.fill(`后续填充对话回合 ${i}`);
    await input.press("Enter");
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(i + 1);
    await page.evaluate(
      ({ streamIdx, num }) => {
        (window as SyntheticChatWindow).__mxSyntheticChat!.push(
          streamIdx,
          [
            { type: "start", messageId: `a_fill_${num}` },
            { type: "start-step" },
            { type: "text-start", id: `txt_fill_${num}` },
            {
              type: "text-delta",
              id: `txt_fill_${num}`,
              delta:
                "{{cash-flows}} [inference]\n{{benchmark}} [inference]\n{{concentration}} [inference]\n{{history}} [inference]",
            },
            { type: "text-end", id: `txt_fill_${num}` },
            { type: "finish-step" },
            { type: "finish", finishReason: "stop" },
          ],
          true,
        );
      },
      { streamIdx: i, num: i },
    );
    await expect(panel.locator(".mx-turn-assistant")).toHaveCount(i + 1);
  }

  const transcript = panel.locator(".mx-assistant-transcript");
  expect(await transcript.evaluate(node => node.scrollHeight > node.clientHeight)).toBe(true);
  await transcript.evaluate(node => {
    node.scrollTop = 0;
  });
  const oldRetryButton = firstTurn.getByRole("button", { name: "重试", exact: true });
  await oldRetryButton.focus();
  await page.keyboard.press("Enter");

  const activeStatus = panel.locator("[data-assistant-status]");
  await expect(activeStatus).toBeVisible();
  await expect(activeStatus).toBeFocused();
  await expect(activeStatus).toBeInViewport();
  const focusGeometry = await panel.evaluate(() => {
    const scroller = document.querySelector<HTMLElement>(".mx-assistant-transcript")!;
    const active = document.activeElement as HTMLElement | null;
    if (!active) return null;
    const sRect = scroller.getBoundingClientRect();
    const aRect = active.getBoundingClientRect();
    return {
      insideTranscript: aRect.top >= sRect.top - 1 && aRect.bottom <= sRect.bottom + 1,
      insideViewport: aRect.top >= 0 && aRect.bottom <= window.innerHeight,
    };
  });
  expect(focusGeometry).toEqual({ insideTranscript: true, insideViewport: true });

  await page.emulateMedia({ reducedMotion: "reduce" });
  const reducedMotionLayer = await activeStatus.evaluate(node => {
    const layer = node.querySelector<HTMLElement>('[data-slot="ai-shimmer-layer"]');
    return layer ? { display: getComputedStyle(layer).display, animationName: getComputedStyle(layer).animationName } : null;
  });
  expect(reducedMotionLayer?.display).toBe("none");
  expect(reducedMotionLayer?.animationName).toBe("none");
  await expect(activeStatus).toContainText("思考中…");

  await panel.getByRole("button", { name: "停止", exact: true }).click();
  await panel.getByRole("button", { name: "历史对话", exact: true }).click();
  await panel.getByRole("button", { name: "Interrupted history turn", exact: true }).click();
  const historySteps = panel.locator(".mx-turn-assistant details.mx-assistant-steps");
  await expect(historySteps).toBeVisible();
  await historySteps.locator("summary").click();
  await expect(historySteps.locator('[data-step-status="interrupted"]')).toContainText("已中断");

  expect((await new AxeBuilder({ page }).include("#mx-assistant-panel").analyze()).violations).toEqual([]);
});
