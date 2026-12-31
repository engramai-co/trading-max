import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { backendFixture } from "../tests/loading/fixtures";
import { previewCitation } from "./citation-preview";

const ROUNDS = 30;
const P95_BUDGET_MS = 100;
const SAMPLE_TIMEOUT_MS = 5000;
const latencyTest = test.extend({ trace: "off" });
const p95 = (values: number[]) =>
  [...values].sort((a, b) => a - b)[Math.ceil(values.length * 0.95) - 1];

type SyntheticChatController = {
  push: (streamIndex: number, chunks: unknown[], finish?: boolean) => void;
  streamCount: () => number;
};

type FrameProbeReport = {
  sameBodyNode: boolean;
  alwaysConnected: boolean;
  heightBefore: number;
  finalHeight: number;
  finalInlineMinHeight: string;
  excessBlankPx: number;
  frameCount: number;
  maxUserShiftPx: number;
  maxTurnTopShiftPx: number;
  maxLowerAnchorShiftPx: number;
};

type SyntheticChatWindow = typeof window & {
  __mxSyntheticChat?: SyntheticChatController;
  __mxLatencyPromise?: Promise<{ ms: number; sawTouchEnd: boolean }>;
  __mxFrameProbe?: {
    stop: () => Promise<FrameProbeReport>;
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
      return route.fulfill({ json: { ...(backendFixture(url) as object), assistantVisible: true, assistantEnabled: true } });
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
    const normalizeEventTimeStamp = (ts: number) =>
      ts > 1e12 ? ts - performance.timeOrigin : ts;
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

    (window as SyntheticChatWindow).__mxLatencyPromise = new Promise<{ ms: number; sawTouchEnd: boolean }>((resolve, reject) => {
      let settled = false;
      let observer: MutationObserver | null = null;
      let releaseTs: number | null = null;
      let sawTouchEnd = false;

      const recordRelease = (event: Event) => {
        if (event.type === "touchend") sawTouchEnd = true;
        const ts = normalizeEventTimeStamp(event.timeStamp);
        if (ts > 0 && (releaseTs === null || ts < releaseTs)) {
          releaseTs = ts;
        }
      };

      const cleanupListeners = () => {
        button.removeEventListener("pointerup", recordRelease, true);
        button.removeEventListener("mouseup", recordRelease, true);
        button.removeEventListener("touchend", recordRelease, true);
      };

      const timer = window.setTimeout(() => {
        if (settled) return;
        settled = true;
        cleanupListeners();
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
            cleanupListeners();
            observer?.disconnect();
            resolve({ ms: Math.max(0, performance.now() - started), sawTouchEnd });
          });
        });
      };

      const onClick = (event: MouseEvent) => {
        const clickTs = normalizeEventTimeStamp(event.timeStamp);
        const started =
          releaseTs !== null && clickTs - releaseTs >= 0 && clickTs - releaseTs < 2000
            ? Math.min(releaseTs, clickTs)
            : clickTs;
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

      button.addEventListener("pointerup", recordRelease, { capture: true });
      button.addEventListener("mouseup", recordRelease, { capture: true });
      button.addEventListener("touchend", recordRelease, { capture: true });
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

test("paints verified blocks before the stream closes and replays the same answer", async ({ page }, info) => {
  const prompt = "How much of my ISA is in SYNT?";
  const first = {
    type: "data-maxai-block",
    data: {
      attempt_id: "att_verified", block_id: "blk_first", seq: 1, text: "The SYNT position is worth £48.",
      citations: [{
        source: "holdings", tool: "list_holdings", evidenceId: "ev_position",
        arguments: { snapshotId: "synthetic-loading", scope: "isa", ticker: "SYNT", field: "/data/items/0/current_value_gbp" },
      }],
    },
  };
  const second = {
    type: first.type,
    data: { ...first.data, block_id: "blk_second", seq: 2, text: " The rest of the account is diversified.", citations: [] },
  };
  const outcome = { type: "data-turn-outcome", data: { attempt_id: "att_verified", outcome: "partial" } };
  await installSyntheticChatHarness(page, {
    list: [{ id: "verified", title: prompt }],
    byId: {
      verified: {
        id: "verified", messages: [
          { id: "question", role: "user", parts: [{ type: "text", text: prompt }] },
          { id: "reply", role: "assistant", parts: [first, second, outcome] },
        ],
      },
    },
  });
  await page.goto("/");
  const trigger = page.locator("[data-assistant-trigger]");
  const panel = page.locator("#mx-assistant-panel");
  const input = panel.locator(".mx-assistant-composer textarea");
  const answer = panel.locator(".mx-assistant-answer");
  const lines = answer.locator(".mx-reading-line");
  const status = answer.locator(".mx-assistant-turn-status");
  await trigger.click();
  await input.fill(prompt);
  await panel.locator(".mx-assistant-send").click();
  await expect.poll(() => page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount())).toBe(1);

  const firstBlockToPaint = await page.evaluate(async block => {
    const started = performance.now();
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [{ type: "start", messageId: "reply" }, block]);
    const transcript = document.querySelector(".mx-assistant-transcript")!;
    const clip = transcript.getBoundingClientRect();
    const frame = () => new Promise(requestAnimationFrame);
    while (performance.now() - started < 5000) {
      await frame();
      const line = transcript.querySelector(".mx-assistant-answer .mx-reading-line");
      const bounds = line?.getBoundingClientRect();
      if (bounds?.width && bounds.bottom > clip.top && bounds.top < clip.bottom && getComputedStyle(line!).opacity === "1") {
        await frame();
        return performance.now() - started;
      }
    }
    throw new Error("The first verified block never became visible.");
  }, first);
  console.log(`${info.project.name} first block to visible paint: ${firstBlockToPaint.toFixed(1)} ms`);
  await expect(lines).toHaveCount(1);
  await expect(lines.first()).toContainText(first.data.text);
  await expect(status).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "停止", exact: true })).toBeVisible();
  const firstLine = await lines.first().elementHandle();
  const evidence = await previewCitation(page, lines.first().locator(".mx-reading-source"));
  await expect(evidence).toHaveAttribute("href", /\/holdings\?.*snapshotId=synthetic-loading/);

  await page.evaluate(({ second, outcome }) => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [second, outcome, { type: "finish", finishReason: "stop" }], true);
  }, { second, outcome });
  await expect(lines).toHaveCount(2);
  await expect(lines.nth(1)).toHaveText(second.data.text.trim());
  await expect(status).toHaveText("这次回复只回答了部分内容。");
  await expect(panel.getByRole("button", { name: "停止", exact: true })).toHaveCount(0);
  expect(await firstLine!.evaluate(node => node.isConnected)).toBe(true);
  const liveText = await answer.textContent();
  await evidence.click();
  await expect(page).toHaveURL(/\/holdings\?.*q=SYNT/);

  await page.reload();
  if (!await panel.isVisible()) await trigger.click();
  await panel.getByRole("button", { name: "历史对话", exact: true }).click();
  await panel.getByRole("button", { name: prompt, exact: true }).click();
  await expect(lines).toHaveCount(2);
  await expect(status).toHaveText("这次回复只回答了部分内容。");
  expect(await answer.textContent()).toBe(liveText);
});

latencyTest("measures send, stop, toolStart, and verifying visual feedback p95 separately from activation event.timeStamp across 30 synthetic rounds", { tag: "@solo" }, async ({
  page,
  isMobile,
}) => {
  latencyTest.setTimeout(120_000);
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
    if (isMobile) await sendButton.tap();
    else await sendButton.click();
    const sendSample = await page.evaluate(() => (window as SyntheticChatWindow).__mxLatencyPromise!);
    expect(sendSample.sawTouchEnd).toBe(isMobile);
    sendSamples.push(sendSample.ms);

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
        {
          type: "text-delta",
          id: `txt_${round}`,
          delta: "{{/data/period_pnl_gbp}} [ev_period]\n",
        },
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
    if (isMobile) await stopButton.tap();
    else await stopButton.click();
    const stopSample = await page.evaluate(() => (window as SyntheticChatWindow).__mxLatencyPromise!);
    expect(stopSample.sawTouchEnd).toBe(isMobile);
    stopSamples.push(stopSample.ms);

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
  if (isMobile && process.platform === "linux" && process.env.CI_PREVIEW) return;

  expect(summary.p95.sendMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.stopMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.toolStartMs).toBeLessThanOrEqual(P95_BUDGET_MS);
  expect(summary.p95.verifyingMs).toBeLessThanOrEqual(P95_BUDGET_MS);
});

for (const { rootFontSize, scale } of [
  { rootFontSize: "125%", scale: 1.25 },
  { rootFontSize: "200%", scale: 2 },
] as const) {
  test(`keeps persistent turn container, releases handoff height with no trailing gap, and preserves stick-to-bottom and scroll-up anchors at ${rootFontSize} font`, async ({
    page,
  }) => {
    await installSyntheticChatHarness(page);
    await page.goto("/analytics?scope=isa&range=3M");
    await page.locator("html").evaluate((node, size) => {
      node.style.fontSize = size;
    }, rootFontSize);
    await expect(page.locator("html")).toHaveCSS("font-size", `${16 * scale}px`);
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
        { type: "text-delta", id: "txt_long", delta: "{{/data/total_value_gbp}} [ev_ov]\n" },
      ]);
    });

    const statusNode = panel.locator('[data-assistant-status][data-turn-phase="verifying"]');
    await expect(statusNode).toBeVisible();
    await expect(statusNode).toHaveCSS("font-size", `${13 * scale}px`);
    await expect(statusNode).toHaveCSS("line-height", `${20 * scale}px`);
    await expect(panel.locator('.mx-assistant-work [data-step-status="complete"]')).toHaveCount(3);

    await page.evaluate(() => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const userTurn = host.querySelector<HTMLElement>(".mx-turn-user")!;
      const turnBody = host.querySelector<HTMLElement>("[data-turn-body]")!;
      const composer = host.querySelector<HTMLElement>(".mx-assistant-composer")!;
      const initialUserTop = userTurn.getBoundingClientRect().top;
      const initialTurnTop = turnBody.getBoundingClientRect().top;
      const initialComposerTop = composer.getBoundingClientRect().top;
      const heightBefore = turnBody.getBoundingClientRect().height;
      let maxUserShiftPx = 0;
      let maxTurnTopShiftPx = 0;
      let maxLowerAnchorShiftPx = 0;
      let alwaysConnected = true;
      let frameCount = 0;
      let sampleFrame: number;

      const sample = () => {
        frameCount += 1;
        const currentBody = host.querySelector<HTMLElement>("[data-turn-body]");
        if (!userTurn.isConnected || !currentBody?.isConnected || !composer.isConnected) {
          alwaysConnected = false;
        }
        const userShift = Math.abs(userTurn.getBoundingClientRect().top - initialUserTop);
        const turnShift = currentBody
          ? Math.abs(currentBody.getBoundingClientRect().top - initialTurnTop)
          : Infinity;
        const composerShift = Math.abs(composer.getBoundingClientRect().top - initialComposerTop);
        if (userShift > maxUserShiftPx) maxUserShiftPx = userShift;
        if (turnShift > maxTurnTopShiftPx) maxTurnTopShiftPx = turnShift;
        if (composerShift > maxLowerAnchorShiftPx) maxLowerAnchorShiftPx = composerShift;
        sampleFrame = requestAnimationFrame(sample);
      };
      sampleFrame = requestAnimationFrame(sample);

      (window as SyntheticChatWindow).__mxFrameProbe = {
        stop: async () => {
          const sampleUntil = performance.now() + 360;
          for (let frame = 0; frame < 4 || performance.now() < sampleUntil; frame++) {
            await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
          }
          cancelAnimationFrame(sampleFrame);
          const finalBody = host.querySelector<HTMLElement>("[data-turn-body]");
          const bodyRect = finalBody?.getBoundingClientRect();
          const children = finalBody ? Array.from(finalBody.children) as HTMLElement[] : [];
          const lastChildRect = children.at(-1)?.getBoundingClientRect();
          const excessBlankPx =
            bodyRect && lastChildRect ? Math.max(0, bodyRect.bottom - lastChildRect.bottom) : 0;
          return {
            sameBodyNode: finalBody === turnBody,
            alwaysConnected,
            heightBefore,
            finalHeight: bodyRect?.height ?? 0,
            finalInlineMinHeight: finalBody?.style.minHeight ?? "",
            excessBlankPx,
            frameCount,
            maxUserShiftPx,
            maxTurnTopShiftPx,
            maxLowerAnchorShiftPx,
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
    const typographyMetrics = await panel.evaluate(() => {
      const lines = Array.from(document.querySelectorAll<HTMLElement>(".mx-assistant-answer .mx-reading-line"));
      const sources = Array.from(document.querySelectorAll<HTMLElement>(".mx-assistant-answer .mx-reading-source"));
      const lineStyle = lines[0] ? getComputedStyle(lines[0]) : null;
      const sourceStyle = sources[0] ? getComputedStyle(sources[0]) : null;
      return {
        bodyFontSize: lineStyle ? parseFloat(lineStyle.fontSize) : 0,
        bodyLineHeight: lineStyle ? parseFloat(lineStyle.lineHeight) : 0,
        sourceFontSize: sourceStyle ? parseFloat(sourceStyle.fontSize) : 0,
        maxLineBoxHeight: Math.max(...lines.map(el => el.getBoundingClientRect().height)),
      };
    });
    expect(typographyMetrics.bodyFontSize).toBeCloseTo(14 * scale, 1);
    expect(typographyMetrics.bodyLineHeight).toBeCloseTo(22 * scale, 1);
    expect(typographyMetrics.sourceFontSize).toBeCloseTo(13 * scale, 1);
    expect(typographyMetrics.maxLineBoxHeight).toBeGreaterThan(22 * scale - 1);
    if (scale >= 2) {
      expect(typographyMetrics.maxLineBoxHeight).toBeGreaterThanOrEqual(22 * scale * 1.8);
    }
    expect(normalProbe.sameBodyNode).toBe(true);
    expect(normalProbe.alwaysConnected).toBe(true);
    expect(normalProbe.frameCount).toBeGreaterThanOrEqual(4);
    expect(normalProbe.maxUserShiftPx).toBeLessThanOrEqual(1);
    expect(normalProbe.maxTurnTopShiftPx).toBeLessThanOrEqual(1);
    expect(normalProbe.maxLowerAnchorShiftPx).toBeLessThanOrEqual(1);
    expect(normalProbe.finalInlineMinHeight).toBe("");
    expect(normalProbe.excessBlankPx).toBeLessThanOrEqual(1);

    const longTurnHeight = normalProbe.finalHeight;
    const firstTurn = panel.locator(".mx-turn-assistant").first();
    await firstTurn.getByRole("button", { name: "重试", exact: true }).click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(2);
    await expect(panel.locator("[data-assistant-status]")).toBeVisible();

    const streamingRetryHeight = await panel
      .locator("[data-turn-body]")
      .first()
      .evaluate(node => node.getBoundingClientRect().height);
    expect(streamingRetryHeight).toBeGreaterThanOrEqual(longTurnHeight - 1);

    const transcript = panel.locator(".mx-assistant-transcript");
    await transcript.evaluate(node => {
      node.scrollTop = 0;
    });

    await page.evaluate(() => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const exchange = host.querySelector<HTMLElement>("[data-exchange-id]")!;
      const userTurn = exchange.querySelector<HTMLElement>(".mx-turn-user")!;
      const turnBody = exchange.querySelector<HTMLElement>("[data-turn-body]")!;
      const composer = host.querySelector<HTMLElement>(".mx-assistant-composer")!;
      const initialUserTop = userTurn.getBoundingClientRect().top;
      const initialTurnTop = turnBody.getBoundingClientRect().top;
      const initialComposerTop = composer.getBoundingClientRect().top;
      const heightBefore = turnBody.getBoundingClientRect().height;
      let maxUserShiftPx = 0;
      let maxTurnTopShiftPx = 0;
      let maxLowerAnchorShiftPx = 0;
      let alwaysConnected = true;
      let frameCount = 0;
      let active = true;

      const sample = () => {
        frameCount += 1;
        const currentBody = exchange.querySelector<HTMLElement>("[data-turn-body]");
        if (!exchange.isConnected || !userTurn.isConnected || !currentBody?.isConnected || !composer.isConnected) {
          alwaysConnected = false;
        }
        const userShift = Math.abs(userTurn.getBoundingClientRect().top - initialUserTop);
        const turnShift = currentBody
          ? Math.abs(currentBody.getBoundingClientRect().top - initialTurnTop)
          : Infinity;
        const composerShift = Math.abs(composer.getBoundingClientRect().top - initialComposerTop);
        if (userShift > maxUserShiftPx) maxUserShiftPx = userShift;
        if (turnShift > maxTurnTopShiftPx) maxTurnTopShiftPx = turnShift;
        if (composerShift > maxLowerAnchorShiftPx) maxLowerAnchorShiftPx = composerShift;
        if (active) requestAnimationFrame(sample);
      };
      requestAnimationFrame(sample);

      (window as SyntheticChatWindow).__mxFrameProbe = {
        stop: async () => {
          await new Promise<void>(resolve => window.setTimeout(resolve, 360));
          active = false;
          await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
          const finalBody = exchange.querySelector<HTMLElement>("[data-turn-body]");
          const bodyRect = finalBody?.getBoundingClientRect();
          const children = finalBody ? Array.from(finalBody.children) as HTMLElement[] : [];
          const lastChildRect = children.at(-1)?.getBoundingClientRect();
          const excessBlankPx =
            bodyRect && lastChildRect ? Math.max(0, bodyRect.bottom - lastChildRect.bottom) : 0;
          return {
            sameBodyNode: finalBody === turnBody,
            alwaysConnected,
            heightBefore,
            finalHeight: bodyRect?.height ?? 0,
            finalInlineMinHeight: finalBody?.style.minHeight ?? "",
            excessBlankPx,
            frameCount,
            maxUserShiftPx,
            maxTurnTopShiftPx,
            maxLowerAnchorShiftPx,
          };
        },
      };
    });

    await page.evaluate(() => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        1,
        [
          { type: "start", messageId: "a_retry_short" },
          { type: "start-step" },
          { type: "text-start", id: "txt_r1" },
          { type: "text-delta", id: "txt_r1", delta: "Unverified short retry [ev_missing]" },
          { type: "text-end", id: "txt_r1" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    });

    await expect(firstTurn).toHaveAttribute("data-turn-status", "failed");
    const retryProbe = await page.evaluate(() => (window as SyntheticChatWindow).__mxFrameProbe!.stop());
    expect(retryProbe.sameBodyNode).toBe(true);
    expect(retryProbe.alwaysConnected).toBe(true);
    expect(retryProbe.maxUserShiftPx).toBeLessThanOrEqual(1);
    expect(retryProbe.maxTurnTopShiftPx).toBeLessThanOrEqual(1);
    expect(retryProbe.maxLowerAnchorShiftPx).toBeLessThanOrEqual(1);
    expect(retryProbe.finalInlineMinHeight).toBe("");
    expect(retryProbe.finalHeight).toBeLessThan(retryProbe.heightBefore - 20);
    expect(retryProbe.excessBlankPx).toBeLessThanOrEqual(1);

    let streamIdx = 2;
    await transcript.evaluate(view => {
      const states: string[] = [];
      const begin = performance.now();
      const probe = (what: string) => {
        const last = view.querySelectorAll<HTMLElement>(".mx-turn-assistant").item(view.querySelectorAll(".mx-turn-assistant").length - 1);
        states.push([Math.round(performance.now()-begin), what, view.scrollTop, view.clientHeight, view.scrollHeight, last?.dataset.turnStatus, last?.querySelector<HTMLElement>("[data-turn-body]")?.style.minHeight, document.querySelector<HTMLButtonElement>(".mx-assistant-jump")?.disabled].join(":"));
        if (states.length > 32) states.shift();
      };
      Object.assign(window, { __probe: probe, __result: states });
      view.addEventListener("scroll", () => probe("scroll"), {passive:true});
      probe("start");
    });
    let expectedTurns = 1;
    for (let i = 0; i < 6; i++) {
      const overflowing = await transcript.evaluate(node => node.scrollHeight > node.clientHeight + 80);
      if (overflowing) break;
      await input.fill(`溢出测试回合 ${i + 1}`);
      await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
      await panel.locator(".mx-assistant-send").click();
      await expect.poll(() =>
        page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
      ).toBe(streamIdx + 1);
      await page.evaluate(
        ({ idx, num }) => {
          (window as SyntheticChatWindow).__mxSyntheticChat!.push(
            idx,
            [
              { type: "start", messageId: `a_ovf_${num}` },
              { type: "start-step" },
              { type: "text-start", id: `txt_ovf_${num}` },
              {
                type: "text-delta",
                id: `txt_ovf_${num}`,
                delta:
                  "{{cash-flows}} [inference]\n{{benchmark}} [inference]\n{{concentration}} [inference]\n{{history}} [inference]",
              },
              { type: "text-end", id: `txt_ovf_${num}` },
              { type: "finish-step" },
              { type: "finish", finishReason: "stop" },
            ],
            true,
          );
        },
        { idx: streamIdx, num: i + 1 },
      );
      streamIdx += 1;
      expectedTurns += 1;
      await expect(panel.locator(".mx-turn-assistant")).toHaveCount(expectedTurns);
      await expect(panel.locator(".mx-turn-assistant").last().locator(".mx-reading-line")).toHaveCount(4);
    }
    expect(await transcript.evaluate(node => node.scrollHeight > node.clientHeight + 40)).toBe(true);

    const jumpButton = panel.locator(".mx-assistant-jump");
    const clicking = await jumpButton.isEnabled();
    try {
    if (clicking) {
      await jumpButton.click();
    } else {
      await transcript.evaluate(node => {
        node.scrollTop = node.scrollHeight;
      });
    }
    await expect.poll(() =>
      transcript.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop),
    ).toBeLessThanOrEqual(4);

    } finally {
      console.log("DIAGNOSTIC", clicking ? "button" : "direct", await page.evaluate(() => {
        const trace = window as unknown as {__probe: (s:string)=>void; __result: string[]};
        trace.__probe("end");
        return trace.__result.join("/");
      }));
    }
    await input.fill("贴底跟随验证回合");
    await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
    await panel.locator(".mx-assistant-send").click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(streamIdx + 1);
    const followStreamIdx = streamIdx;
    streamIdx += 1;

    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
        { type: "start", messageId: "a_follow" },
        { type: "start-step" },
        {
          type: "tool-input-available",
          toolCallId: "t_f1",
          toolName: "portfolio_overview",
          input: { args: { scope: "isa" } },
        },
        {
          type: "tool-input-available",
          toolCallId: "t_f2",
          toolName: "period_performance",
          input: { args: { scope: "isa", range: "3M" } },
        },
      ]);
    }, followStreamIdx);

    await expect(panel.locator('.mx-assistant-work [data-step-status="running"]')).toHaveCount(2);
    const followGeometry = await panel.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const status = scroller.querySelector<HTMLElement>("[data-assistant-status]")!;
      const running = scroller.querySelectorAll<HTMLElement>('.mx-assistant-work [data-step-status="running"]');
      const lastRunning = running[running.length - 1]!;
      const sRect = scroller.getBoundingClientRect();
      const stRect = status.getBoundingClientRect();
      const lrRect = lastRunning.getBoundingClientRect();
      return {
        distanceFromBottom: scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop,
        statusVisible: stRect.top >= sRect.top - 1 && stRect.bottom <= sRect.bottom + 1,
        toolVisible: lrRect.top >= sRect.top - 1 && lrRect.bottom <= sRect.bottom + 1,
      };
    });
    expect(followGeometry.distanceFromBottom).toBeLessThanOrEqual(4);
    expect(followGeometry.statusVisible).toBe(true);
    expect(followGeometry.toolVisible).toBe(true);

    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        idx,
        [
          {
            type: "tool-output-available",
            toolCallId: "t_f1",
            output: {
              evidence_id: "ev_f1",
              status: "ok",
              scope: "isa",
              data: { total_value_gbp: 12345.67, cash_gbp: 456.78 },
            },
          },
          {
            type: "tool-output-available",
            toolCallId: "t_f2",
            output: {
              evidence_id: "ev_f2",
              status: "ok",
              scope: "isa",
              data: { period_pnl_gbp: 21.5, window_start: "2026-11-12", window_end: "2026-11-13" },
            },
          },
          { type: "finish-step" },
          {
            type: "data-maxai-block", data: {
              attempt_id: "att_follow", block_id: "blk_follow", seq: 1,
              text: "账户继续持有这些资产，期间净值有所变动。", citations: [],
            },
          },
        ],
      );
    }, followStreamIdx);
    await expect(panel.locator(".mx-turn-assistant").last().locator(".mx-reading-line")).toHaveCount(1);
    expect(await transcript.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop)).toBeLessThanOrEqual(4);
    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
        { type: "data-turn-outcome", data: { attempt_id: "att_follow", outcome: "answered" } },
        { type: "finish", finishReason: "stop" },
      ], true);
    }, followStreamIdx);
    await expect(panel.locator(".mx-turn-assistant").last()).toHaveAttribute("data-turn-status", "completed");
    await expect.poll(() => transcript.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop)).toBeLessThanOrEqual(4);

    await input.fill("底部短错误原位重试贴底验证");
    await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
    await panel.locator(".mx-assistant-send").click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(streamIdx + 1);
    const shortErrorIdx = streamIdx;
    streamIdx += 1;
    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        idx,
        [
          { type: "start", messageId: "a_short_err" },
          { type: "start-step" },
          { type: "text-start", id: "txt_short_err" },
          { type: "text-delta", id: "txt_short_err", delta: "Unverified short error [ev_missing]" },
          { type: "text-end", id: "txt_short_err" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    }, shortErrorIdx);
    const lastFailedTurn = panel.locator(".mx-turn-assistant").last();
    await expect(lastFailedTurn).toHaveAttribute("data-turn-status", "failed");
    await expect.poll(() =>
      lastFailedTurn.locator("[data-turn-body]").evaluate(node => node.style.minHeight),
    ).toBe("");

    if (await jumpButton.isEnabled()) {
      await jumpButton.click();
    } else {
      await transcript.evaluate(node => {
        node.scrollTop = node.scrollHeight;
      });
    }
    await expect.poll(() =>
      transcript.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop),
    ).toBeLessThanOrEqual(4);

    await lastFailedTurn.getByRole("button", { name: "重试", exact: true }).click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(streamIdx + 1);
    const inPlaceRetryIdx = streamIdx;
    streamIdx += 1;
    await expect(panel.locator("[data-assistant-status]")).toBeVisible();

    await page.evaluate(
      () => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))),
    );

    const retryTools = [
      { id: "rt_1", name: "portfolio_overview", input: { args: { scope: "isa" } } },
      { id: "rt_2", name: "period_performance", input: { args: { scope: "isa", range: "3M" } } },
      { id: "rt_3", name: "compare_benchmarks", input: { args: { scope: "isa", benchmark: "VOO", range: "3M" } } },
      { id: "rt_4", name: "list_holdings", input: { args: { scope: "isa" } } },
      { id: "rt_5", name: "lookthrough_exposure", input: { args: { scope: "isa" } } },
      { id: "rt_6", name: "data_freshness", input: {} },
    ];
    await page.evaluate(
      ({ idx, first }) => {
        (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
          { type: "start", messageId: "a_retry_follow" },
          { type: "start-step" },
          {
            type: "tool-input-available",
            toolCallId: first.id,
            toolName: first.name,
            input: first.input,
          },
        ]);
      },
      { idx: inPlaceRetryIdx, first: retryTools[0] },
    );
    await expect(panel.locator('.mx-assistant-work [data-step-status="running"]')).toHaveCount(1);

    for (let i = 1; i < retryTools.length; i++) {
      await page.evaluate(
        ({ idx, tool }) => {
          (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
            {
              type: "tool-input-available",
              toolCallId: tool.id,
              toolName: tool.name,
              input: tool.input,
            },
          ]);
        },
        { idx: inPlaceRetryIdx, tool: retryTools[i] },
      );
      await expect(panel.locator('.mx-assistant-work [data-step-status="running"]')).toHaveCount(i + 1);
    }

    const retryFollowGeometry = await panel.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const running = scroller.querySelectorAll<HTMLElement>('.mx-assistant-work [data-step-status="running"]');
      const lastRunning = running[running.length - 1]!;
      const sRect = scroller.getBoundingClientRect();
      const lrRect = lastRunning.getBoundingClientRect();
      return {
        distanceFromBottom: scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop,
        lastToolVisible: lrRect.top >= sRect.top - 1 && lrRect.bottom <= sRect.bottom + 1,
      };
    });
    expect(retryFollowGeometry.distanceFromBottom).toBeLessThanOrEqual(4);
    expect(retryFollowGeometry.lastToolVisible).toBe(true);

    await transcript.evaluate(node => {
      node.scrollTop = 0;
    });
    await expect(jumpButton).toBeEnabled();

    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
        {
          type: "tool-input-available",
          toolCallId: "rt_7",
          toolName: "recent_decisions",
          input: { args: { scope: "isa" } },
        },
        {
          type: "tool-input-available",
          toolCallId: "rt_8",
          toolName: "upcoming_events",
          input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31" } },
        },
      ]);
    }, inPlaceRetryIdx);
    await expect(panel.locator('.mx-assistant-work [data-step-status="running"]')).toHaveCount(8);
    expect(await transcript.evaluate(node => node.scrollTop)).toBeLessThanOrEqual(1);

    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        idx,
        [
          {
            type: "tool-output-available",
            toolCallId: "rt_1",
            output: {
              evidence_id: "ev_rt1",
              status: "ok",
              scope: "isa",
              data: { total_value_gbp: 12345.67, cash_gbp: 456.78 },
            },
          },
          { type: "finish-step" },
          { type: "start-step" },
          { type: "text-start", id: "txt_rt" },
          {
            type: "text-delta",
            id: "txt_rt",
            delta: "{{/data/total_value_gbp}} [ev_rt1]\n{{cash-flows}} [inference]",
          },
          { type: "text-end", id: "txt_rt" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    }, inPlaceRetryIdx);
    await expect(panel.locator(".mx-turn-assistant").last()).toHaveAttribute("data-turn-status", "completed");
    expect(await transcript.evaluate(node => node.scrollTop)).toBeLessThanOrEqual(1);
    await expect.poll(() =>
      panel.locator("[data-turn-body]").last().evaluate(node => node.style.minHeight),
    ).toBe("");

    if (await jumpButton.isEnabled()) {
      await jumpButton.click();
    } else {
      await transcript.evaluate(node => {
        node.scrollTop = node.scrollHeight;
      });
    }
    await expect.poll(() =>
      transcript.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop),
    ).toBeLessThanOrEqual(4);

    const preRetryScroll = await panel.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const lastTurn = Array.from(scroller.querySelectorAll<HTMLElement>(".mx-turn-assistant")).at(-1)!;
      const retryBtn = lastTurn.querySelector<HTMLElement>('button[aria-label="重试"]')!;
      const sRect = scroller.getBoundingClientRect();
      const bRect = retryBtn.getBoundingClientRect();
      const maxScroll = scroller.scrollHeight - scroller.clientHeight;
      const roomBelow = Math.floor(sRect.bottom - bRect.bottom - 16);
      const deltaUp = Math.min(maxScroll, Math.max(0, roomBelow));
      scroller.scrollTop = Math.max(0, maxScroll - deltaUp);
      const turnRectAfterScroll = lastTurn.getBoundingClientRect();
      return {
        scrollTop: scroller.scrollTop,
        deltaUp,
        turnTop: turnRectAfterScroll.top,
        turnTopVisible: turnRectAfterScroll.top >= sRect.top + 1,
      };
    });
    expect(preRetryScroll.deltaUp).toBeGreaterThanOrEqual(24);
    await expect(jumpButton).toBeEnabled();

    await panel.locator(".mx-turn-assistant").last().getByRole("button", { name: "重试", exact: true }).click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(streamIdx + 1);
    const scrolledUpRetryIdx = streamIdx;
    streamIdx += 1;
    await expect(panel.locator("[data-assistant-status]")).toBeVisible();
    await page.evaluate(
      () => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))),
    );
    const afterClickState = await panel.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const lastTurn = Array.from(scroller.querySelectorAll<HTMLElement>(".mx-turn-assistant")).at(-1)!;
      return {
        scrollTop: scroller.scrollTop,
        distanceFromBottom: scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop,
        turnTop: lastTurn.getBoundingClientRect().top,
      };
    });
    if (preRetryScroll.turnTopVisible) {
      expect(Math.abs(afterClickState.turnTop - preRetryScroll.turnTop)).toBeLessThanOrEqual(1);
    }
    expect(afterClickState.distanceFromBottom).toBeGreaterThanOrEqual(24);
    await expect(jumpButton).toBeEnabled();

    await page.evaluate(
      ({ idx, tools }) => {
        (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
          { type: "start", messageId: "a_retry_scrolled_up" },
          { type: "start-step" },
          ...tools.map(tool => ({
            type: "tool-input-available",
            toolCallId: `up_${tool.id}`,
            toolName: tool.name,
            input: tool.input,
          })),
        ]);
      },
      { idx: scrolledUpRetryIdx, tools: retryTools },
    );
    await expect(panel.locator('.mx-assistant-work [data-step-status="running"]')).toHaveCount(6);
    const afterToolsState = await panel.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const lastTurn = Array.from(scroller.querySelectorAll<HTMLElement>(".mx-turn-assistant")).at(-1)!;
      return {
        scrollTop: scroller.scrollTop,
        distanceFromBottom: scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop,
        turnTop: lastTurn.getBoundingClientRect().top,
      };
    });
    expect(Math.abs(afterToolsState.scrollTop - afterClickState.scrollTop)).toBeLessThanOrEqual(1);
    expect(Math.abs(afterToolsState.turnTop - afterClickState.turnTop)).toBeLessThanOrEqual(1);
    expect(afterToolsState.distanceFromBottom).toBeGreaterThanOrEqual(24);
    await expect(jumpButton).toBeEnabled();

    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        idx,
        [
          { type: "finish-step" },
          { type: "start-step" },
          { type: "text-start", id: "txt_up_retry" },
          { type: "text-delta", id: "txt_up_retry", delta: "{{cash-flows}} [inference]\n{{benchmark}} [inference]" },
          { type: "text-end", id: "txt_up_retry" },
          { type: "finish-step" },
          { type: "finish", finishReason: "stop" },
        ],
        true,
      );
    }, scrolledUpRetryIdx);
    await expect(panel.locator(".mx-turn-assistant").last()).toHaveAttribute("data-turn-status", "completed");

    await transcript.evaluate(node => {
      node.scrollTop = 0;
    });
    await expect(jumpButton).toBeEnabled();

    await page.evaluate(() => {
      const host = document.querySelector("#mx-assistant-panel")!;
      const scroller = host.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const topExchange = scroller.querySelector<HTMLElement>("[data-exchange-id]")!;
      const initialTop = topExchange.getBoundingClientRect().top;
      let maxShift = 0;
      let alwaysConnected = true;
      let frameCount = 0;
      let active = true;
      const sample = () => {
        frameCount += 1;
        if (!topExchange.isConnected) alwaysConnected = false;
        const shift = Math.abs(topExchange.getBoundingClientRect().top - initialTop);
        if (shift > maxShift) maxShift = shift;
        if (active) requestAnimationFrame(sample);
      };
      requestAnimationFrame(sample);
      (window as SyntheticChatWindow).__mxFrameProbe = {
        stop: async () => {
          await new Promise<void>(resolve => window.setTimeout(resolve, 320));
          active = false;
          await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
          return {
            sameBodyNode: true,
            alwaysConnected,
            heightBefore: 0,
            finalHeight: scroller.scrollTop,
            finalInlineMinHeight: "",
            excessBlankPx: 0,
            frameCount,
            maxUserShiftPx: maxShift,
            maxTurnTopShiftPx: 0,
            maxLowerAnchorShiftPx: 0,
          };
        },
      };
    });

    await input.fill("上滚后不拉回底部");
    await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
    await panel.locator(".mx-assistant-send").click();
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(streamIdx + 1);
    const scrolledUpIdx = streamIdx;
    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(
        idx,
        [
          { type: "start", messageId: "a_up" },
          { type: "start-step" },
          {
            type: "tool-input-available",
            toolCallId: "t_up1",
            toolName: "period_performance",
            input: { args: { scope: "isa", range: "3M" } },
          },
          {
            type: "tool-output-available",
            toolCallId: "t_up1",
            output: {
              evidence_id: "ev_up1",
              status: "ok",
              scope: "isa",
              data: { period_pnl_gbp: 21.5, window_start: "2026-11-12", window_end: "2026-11-13" },
            },
          },
          { type: "finish-step" },
          {
            type: "data-maxai-block", data: {
              attempt_id: "att_up", block_id: "blk_up_first", seq: 1,
              text: "期内净值有所变动。", citations: [],
            },
          },
        ],
      );
    }, scrolledUpIdx);
    const lastTurn = panel.locator(".mx-turn-assistant").last();
    await expect(lastTurn.locator(".mx-reading-line")).toHaveCount(1);
    expect(await transcript.evaluate(node => node.scrollTop)).toBeLessThanOrEqual(1);
    await page.evaluate(idx => {
      (window as SyntheticChatWindow).__mxSyntheticChat!.push(idx, [
        {
          type: "data-maxai-block", data: {
            attempt_id: "att_up", block_id: "blk_up_second", seq: 2,
            text: "持仓表现也会影响净值。", citations: [],
          },
        },
        { type: "data-turn-outcome", data: { attempt_id: "att_up", outcome: "answered" } },
        { type: "finish", finishReason: "stop" },
      ], true);
    }, scrolledUpIdx);
    await expect(lastTurn).toHaveAttribute("data-turn-status", "completed");
    await expect(lastTurn.locator(".mx-reading-line")).toHaveCount(2);

    const scrollUpProbe = await page.evaluate(() => (window as SyntheticChatWindow).__mxFrameProbe!.stop());
    expect(scrollUpProbe.alwaysConnected).toBe(true);
    expect(scrollUpProbe.finalHeight).toBeLessThanOrEqual(1);
    expect(scrollUpProbe.maxUserShiftPx).toBeLessThanOrEqual(1);
    expect(await lastTurn.locator("[data-turn-body]").evaluate(node => node.style.minHeight)).toBe("");
  });
}

test("verifies separated prelude and retry phases, cross-month selective recovery, unverified failed steps, interrupted history, high-contrast compositor shimmer, silent turn-2 gaps, and visible scrolled retry focus", async ({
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
  await input.fill("检查 AAA、BBB 与跨月日历");
  await input.press("Enter");

  const status = panel.locator("[data-assistant-status]");
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");

  const checkShimmerContrast = async (scheme: "dark" | "light") => {
    await page.locator("html").evaluate((node, nextScheme) => {
      node.setAttribute("data-tm-color-scheme", nextScheme);
    }, scheme);
    return await status.evaluate(node => {
      const host = node.querySelector<HTMLElement>('[data-slot="ai-shimmer"]');
      const layer = node.querySelector<HTMLElement>('[data-slot="ai-shimmer-layer"]');
      const rootStyle = getComputedStyle(document.documentElement);
      const hostStyle = host ? getComputedStyle(host) : null;
      const layerStyle = layer ? getComputedStyle(layer) : null;
      const anim = layer?.getAnimations()[0];
      const effect = anim?.effect as KeyframeEffect | null;
      const keyframes = effect?.getKeyframes?.() ?? [];

      const parseColor = (raw: string): [number, number, number, number] => {
        const nums = raw.match(/[\d.]+/g)?.map(Number) ?? [0, 0, 0, 1];
        return [nums[0] ?? 0, nums[1] ?? 0, nums[2] ?? 0, nums[3] ?? 1];
      };
      const linearize = (channel: number) => {
        const s = channel / 255;
        return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      };
      const luminance = (c: [number, number, number]) =>
        0.2126 * linearize(c[0]) + 0.7152 * linearize(c[1]) + 0.0722 * linearize(c[2]);
      const contrastRatio = (c1: [number, number, number], c2: [number, number, number]) => {
        const l1 = luminance(c1);
        const l2 = luminance(c2);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      };
      const blendChannel = (backdrop: number, src: number, alpha: number, mode: string) => {
        const b = backdrop / 255;
        const s = src / 255;
        let mixed = s;
        if (mode === "color-burn") {
          mixed = b === 1 ? 1 : s === 0 ? 0 : 1 - Math.min(1, (1 - b) / s);
        } else if (mode === "color-dodge") {
          mixed = b === 0 ? 0 : s === 1 ? 1 : Math.min(1, b / (1 - s));
        }
        return ((1 - alpha) * b + alpha * mixed) * 255;
      };

      const fg = parseColor(hostStyle?.color ?? "rgb(0,0,0)");
      const bg = parseColor(hostStyle?.backgroundColor ?? "rgb(255,255,255)");
      const sheen = parseColor(rootStyle.getPropertyValue("--mx-shimmer-sheen").trim());
      const blendMode = layerStyle?.mixBlendMode ?? "normal";
      const peakFg: [number, number, number] = [
        blendChannel(fg[0], sheen[0], sheen[3], blendMode),
        blendChannel(fg[1], sheen[1], sheen[3], blendMode),
        blendChannel(fg[2], sheen[2], sheen[3], blendMode),
      ];
      const peakBg: [number, number, number] = [
        blendChannel(bg[0], sheen[0], sheen[3], blendMode),
        blendChannel(bg[1], sheen[1], sheen[3], blendMode),
        blendChannel(bg[2], sheen[2], sheen[3], blendMode),
      ];

      return {
        hostAnimation: hostStyle?.animationName ?? "",
        layerAnimation: layerStyle?.animationName ?? "",
        blendMode,
        keyframeKeys: [...new Set(keyframes.flatMap(frame => Object.keys(frame)))],
        staticContrast: contrastRatio([fg[0], fg[1], fg[2]], [bg[0], bg[1], bg[2]]),
        peakContrast: contrastRatio(peakFg, peakBg),
      };
    });
  };

  const darkShimmer = await checkShimmerContrast("dark");
  expect(darkShimmer.hostAnimation).toBe("none");
  expect(darkShimmer.layerAnimation).toBe("mx-assistant-shimmer");
  expect(darkShimmer.blendMode).toBe("color-dodge");
  expect(darkShimmer.keyframeKeys).toContain("transform");
  expect(darkShimmer.keyframeKeys).not.toContain("backgroundPosition");
  expect(darkShimmer.staticContrast).toBeGreaterThanOrEqual(4.5);
  expect(darkShimmer.peakContrast).toBeGreaterThanOrEqual(4.5);

  const lightShimmer = await checkShimmerContrast("light");
  expect(lightShimmer.hostAnimation).toBe("none");
  expect(lightShimmer.layerAnimation).toBe("mx-assistant-shimmer");
  expect(lightShimmer.blendMode).toBe("color-burn");
  expect(lightShimmer.staticContrast).toBeGreaterThanOrEqual(4.5);
  expect(lightShimmer.peakContrast).toBeGreaterThanOrEqual(4.5);

  expect((await new AxeBuilder({ page }).include("#mx-assistant-panel").analyze()).violations).toEqual([]);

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
      { type: "text-start", id: "txt_prelude" },
      { type: "text-delta", id: "txt_prelude", delta: "让我继续重试 AAA 并核对跨月日历。" },
      { type: "text-end", id: "txt_prelude" },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
      {
        type: "tool-input-available",
        toolCallId: "t_aaa_retry",
        toolName: "read_research_lens",
        input: { args: { ticker: "AAA", lens: "technical" } },
      },
      {
        type: "tool-input-available",
        toolCallId: "t_nov_fail",
        toolName: "upcoming_events",
        input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
      },
      {
        type: "tool-output-available",
        toolCallId: "t_aaa_retry",
        output: { status: "ok", evidence_id: "ev_aaa", data: { ticker: "AAA" } },
      },
      { type: "tool-output-error", toolCallId: "t_nov_fail", errorText: "calendar_missing" },
      { type: "finish-step" },
    ]);
  });

  await expect(panel.locator('.mx-assistant-work [data-step-status="recovered"]')).toHaveCount(0);
  await expect(panel.locator('.mx-assistant-work [data-step-status="complete"]')).toHaveCount(2);
  await expect(panel.locator('.mx-assistant-work [data-step-status="failed"]')).toHaveCount(2);
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(0, [
      { type: "start-step" },
      {
        type: "tool-input-available",
        toolCallId: "t_dec_ok",
        toolName: "upcoming_events",
        input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31" } },
      },
      {
        type: "tool-output-available",
        toolCallId: "t_dec_ok",
        output: { status: "ok", evidence_id: "ev_dec" },
      },
      {
        type: "tool-input-available",
        toolCallId: "t_same_retry",
        toolName: "portfolio_overview",
        input: { args: { scope: "isa" } },
      },
      { type: "tool-output-error", toolCallId: "t_same_retry", errorText: "transient" },
      {
        type: "tool-output-available",
        toolCallId: "t_same_retry",
        output: { status: "ok", evidence_id: "ev_same" },
      },
      { type: "finish-step" },
    ]);
  });

  await expect(panel.locator('.mx-assistant-work [data-step-status="recovered"]')).toHaveCount(1);
  await expect(panel.locator('.mx-assistant-work [data-step-status="complete"]')).toHaveCount(3);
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
  await expect(unverifiedDisclosure.locator('[data-step-status="failed"]')).toHaveCount(2);
  await expect(unverifiedDisclosure.locator('[data-step-status="complete"]')).toHaveCount(3);
  await expect(unverifiedDisclosure.locator('[data-step-status="recovered"]')).toContainText("已恢复");

  await input.fill("验证第二轮工具间隙不重播上轮终态与分包引用不倒退");
  await input.press("Enter");
  await expect.poll(() =>
    page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
  ).toBe(2);
  const liveAnnouncement = panel.locator("[data-assistant-announcement]");
  await expect(liveAnnouncement).toHaveText("思考中…");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(1, [
      { type: "start", messageId: "a_turn2_silent" },
      { type: "start-step" },
      {
        type: "tool-input-available",
        toolCallId: "t2_pp",
        toolName: "period_performance",
        input: { args: { scope: "isa", range: "3M" } },
      },
    ]);
  });
  await expect(liveAnnouncement).toHaveText("核对区间收益…");
  const seqBeforeGap = await liveAnnouncement.getAttribute("data-announcement-seq");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(1, [
      {
        type: "tool-output-available",
        toolCallId: "t2_pp",
        output: {
          evidence_id: "ev_t2_pp",
          status: "ok",
          scope: "isa",
          data: { period_pnl_gbp: 21.5, window_start: "2026-11-12", window_end: "2026-11-13" },
        },
      },
      { type: "finish-step" },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");
  await expect(liveAnnouncement).toHaveAttribute("data-announcement-seq", seqBeforeGap!);
  await expect(liveAnnouncement).not.toContainText("无法核实");
  await expect(liveAnnouncement).not.toContainText("回复已就绪");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(1, [
      { type: "start-step" },
      { type: "text-start", id: "txt_t2" },
      {
        type: "text-delta",
        id: "txt_t2",
        delta: "{{/data/period_pnl_gbp}} [ev_t2_pp]\n",
      },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "verifying");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(1, [
      { type: "text-delta", id: "txt_t2", delta: "{" },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "verifying");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(1, [
      { type: "text-delta", id: "txt_t2", delta: "{" },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "verifying");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(
      1,
      [
        { type: "text-delta", id: "txt_t2", delta: "cash-flows}} [inference]" },
        { type: "text-end", id: "txt_t2" },
        { type: "finish-step" },
        { type: "finish", finishReason: "stop" },
      ],
      true,
    );
  });
  await expect(panel.locator(".mx-turn-assistant")).toHaveCount(2);
  await expect(liveAnnouncement).toHaveText("回复已就绪。");

  await input.fill("审批暂停续跑后引导语不误报核对来源");
  await input.press("Enter");
  await expect.poll(() =>
    page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
  ).toBe(3);
  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(
      2,
      [
        { type: "start", messageId: "a_approval_turn" },
        { type: "start-step" },
        {
          type: "tool-input-available",
          toolCallId: "t_approve_1",
          toolName: "portfolio_overview",
          input: { args: { scope: "isa" } },
        },
        {
          type: "data-conversation-saved",
          data: { conversation_id: "conv_app", entry_ids: ["e1", "e2"] },
          transient: true,
        },
        {
          type: "message-metadata",
          messageMetadata: { pydantic_ai: { timestamp: "2026-12-08T16:00:00Z" } },
        },
        {
          type: "tool-approval-request",
          approvalId: "appr_1",
          toolCallId: "t_approve_1",
        },
        { type: "finish-step" },
        { type: "finish", finishReason: "stop" },
      ],
      true,
    );
  });
  await expect(status).toHaveAttribute("data-turn-phase", "awaiting_approval");
  const approvalStep = panel.locator('.mx-assistant-work [data-step-status="awaiting_approval"]');
  await expect(approvalStep).toHaveCount(1);
  await expect(approvalStep).toContainText("读取账户记录");
  await expect(approvalStep.locator(".mx-assistant-step-status")).toHaveText("等待确认");
  await expect(approvalStep).not.toContainText("暂不可用");
  await expect(panel.locator('.mx-assistant-work [data-step-status="unavailable"]')).toHaveCount(0);
  await panel.getByRole("button", { name: "确认", exact: true }).click();
  await expect.poll(() =>
    page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
  ).toBe(4);
  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(3, [
      { type: "start", messageId: "a_approval_turn" },
      {
        type: "tool-input-available",
        toolCallId: "t_approve_1",
        toolName: "portfolio_overview",
        input: { args: { scope: "isa" } },
      },
      {
        type: "tool-output-available",
        toolCallId: "t_approve_1",
        output: {
          evidence_id: "ev_app_ov",
          status: "ok",
          scope: "isa",
          data: { total_value_gbp: 12345.67, cash_gbp: 456.78 },
        },
      },
      { type: "start-step" },
      { type: "text-start", id: "txt_app_prelude" },
      { type: "text-delta", id: "txt_app_prelude", delta: "让我再核对一下区间收益。" },
      { type: "text-end", id: "txt_app_prelude" },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "thinking");
  await expect(liveAnnouncement).not.toContainText("核对来源");

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(3, [
      {
        type: "tool-input-available",
        toolCallId: "t_approve_2",
        toolName: "period_performance",
        input: { args: { scope: "isa", range: "3M" } },
      },
    ]);
  });
  await expect(status).toHaveAttribute("data-turn-phase", "tool");
  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(
      3,
      [
        {
          type: "tool-output-available",
          toolCallId: "t_approve_2",
          output: {
            evidence_id: "ev_app_pp",
            status: "ok",
            scope: "isa",
            data: { period_pnl_gbp: 21.5, window_start: "2026-11-12", window_end: "2026-11-13" },
          },
        },
        { type: "finish-step" },
        { type: "start-step" },
        { type: "text-start", id: "txt_app_done" },
        {
          type: "text-delta",
          id: "txt_app_done",
          delta: "{{/data/total_value_gbp}} [ev_app_ov]\n{{/data/period_pnl_gbp}} [ev_app_pp]",
        },
        { type: "text-end", id: "txt_app_done" },
        { type: "finish-step" },
        { type: "finish", finishReason: "stop" },
      ],
      true,
    );
  });
  await expect(panel.locator(".mx-turn-assistant")).toHaveCount(3);

  let nextFillStream = 4;
  for (let i = 3; i <= 6; i++) {
    await input.fill(`后续填充对话回合 ${i}`);
    await input.press("Enter");
    await expect.poll(() =>
      page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
    ).toBe(nextFillStream + 1);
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
      { streamIdx: nextFillStream, num: i },
    );
    nextFillStream += 1;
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
  const historyTurn = panel.locator('[data-exchange-id="u_hist"]');
  await expect(historyTurn).toBeVisible();
  const historySteps = historyTurn.locator(".mx-turn-assistant details.mx-assistant-steps");
  await expect(historySteps).toBeVisible();
  await historySteps.locator("summary").click();
  await expect(historySteps.locator('[data-step-status="interrupted"]')).toContainText("已中断");

  expect((await new AxeBuilder({ page }).include("#mx-assistant-panel").analyze()).violations).toEqual([]);
});

test("wraps long English news citations without horizontal overflow at 100%, 125%, and 200% root font sizes", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await installSyntheticChatHarness(page);
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();

  const panel = page.locator("#mx-assistant-panel");
  const input = panel.locator(".mx-assistant-composer textarea");
  await expect(input).toBeVisible();

  await input.fill("Check long English headline citations");
  await expect(panel.locator(".mx-assistant-send")).toBeEnabled();
  await panel.locator(".mx-assistant-send").click();

  await expect.poll(() =>
    page.evaluate(() => (window as SyntheticChatWindow).__mxSyntheticChat!.streamCount()),
  ).toBe(1);

  await page.evaluate(() => {
    (window as SyntheticChatWindow).__mxSyntheticChat!.push(
      0,
      [
        { type: "start", messageId: "a_long_citation" },
        { type: "start-step" },
        {
          type: "tool-input-available",
          toolCallId: "t_news_1",
          toolName: "research_headline",
          input: { args: { ticker: "TEST", date: "2026-01-30" } },
        },
        {
          type: "tool-input-available",
          toolCallId: "t_news_2",
          toolName: "research_headline",
          input: { args: { ticker: "TEST", date: "2026-01-31" } },
        },
        {
          type: "tool-output-available",
          toolCallId: "t_news_1",
          output: {
            evidence_id: "ev_news_1",
            status: "ok",
            scope: "public_research",
            snapshot_id: "synthetic-motion",
            data: {
              ticker: "TEST",
              title: "Issuer expands foundry output for advanced semiconductors",
              reference: "article",
              publisher: "The Wall Street Journal",
              url: "https://example.invalid/semiconductors",
              role: "lead",
              date: "2026-01-30",
            },
          },
        },
        {
          type: "tool-output-available",
          toolCallId: "t_news_2",
          output: {
            evidence_id: "ev_news_2",
            status: "ok",
            scope: "public_research",
            snapshot_id: "synthetic-motion",
            data: {
              ticker: "TEST",
              title: "Analysts review supply chain resilience for industrial semiconductors",
              reference: "article",
              publisher: "The Wall Street Journal International Markets Desk",
              url: "https://example.invalid/supply-chain",
              role: "lead",
              date: "2026-01-31",
            },
          },
        },
        { type: "finish-step" },
        { type: "start-step" },
        { type: "text-start", id: "txt_news" },
        {
          type: "text-delta",
          id: "txt_news",
          delta: "{{/data/title}} [ev_news_1]\n{{/data/title}} [ev_news_2]",
        },
        { type: "text-end", id: "txt_news" },
        { type: "finish-step" },
        { type: "finish", finishReason: "stop" },
      ],
      true,
    );
  });

  const lines = panel.locator(".mx-assistant-answer .mx-reading-line");
  await expect(lines).toHaveCount(2);
  await expect(lines.nth(0)).toContainText("semiconductors”.");
  await expect(lines.nth(0).locator("button.mx-reading-source")).toContainText("The Wall Street Journal");
  await expect(lines.nth(1).locator("button.mx-reading-source")).toContainText(
    "The Wall Street Journal International Markets Desk",
  );

  const transcript = panel.locator(".mx-assistant-transcript");
  for (const { rootFontSize, scale } of [
    { rootFontSize: "100%", scale: 1 },
    { rootFontSize: "125%", scale: 1.25 },
    { rootFontSize: "200%", scale: 2 },
  ] as const) {
    await page.locator("html").evaluate((node, size) => {
      node.style.fontSize = size;
    }, rootFontSize);
    await expect(page.locator("html")).toHaveCSS("font-size", `${16 * scale}px`);
    await expect(lines.nth(0)).toHaveCSS("font-size", `${14 * scale}px`);
    await expect(lines.nth(0).locator("button.mx-reading-source")).toHaveCSS("font-size", `${13 * scale}px`);

    const metrics = await panel.evaluate(() => {
      const host = document.querySelector<HTMLElement>("#mx-assistant-panel")!;
      const scroller = host.querySelector<HTMLElement>(".mx-assistant-transcript")!;
      const scrollerRect = scroller.getBoundingClientRect();
      const tails = Array.from(host.querySelectorAll<HTMLElement>(".mx-assistant-answer .mx-assistant-source-tail"));
      const firstTail = tails[0];
      const firstWord = firstTail?.querySelector<HTMLElement>(":scope > span");
      const firstButton = firstTail?.querySelector<HTMLElement>("button.mx-reading-source");
      const secondButton = tails[1]?.querySelector<HTMLElement>("button.mx-reading-source");
      const buttons = Array.from(host.querySelectorAll<HTMLElement>(".mx-assistant-answer button.mx-reading-source"));
      return {
        panelScrollWidth: host.scrollWidth,
        panelClientWidth: host.clientWidth,
        transcriptScrollWidth: scroller.scrollWidth,
        transcriptClientWidth: scroller.clientWidth,
        docScrollWidth: document.documentElement.scrollWidth,
        docClientWidth: document.documentElement.clientWidth,
        scrollerLeft: scrollerRect.left,
        scrollerRight: scrollerRect.right,
        firstWordRect: firstWord ? firstWord.getBoundingClientRect().toJSON() : null,
        firstButtonRect: firstButton ? firstButton.getBoundingClientRect().toJSON() : null,
        secondButtonRect: secondButton ? secondButton.getBoundingClientRect().toJSON() : null,
        buttonBounds: buttons.map(button => {
          const rect = button.getBoundingClientRect();
          return { left: rect.left, right: rect.right, width: rect.width, height: rect.height };
        }),
      };
    });

    expect(metrics.transcriptScrollWidth, `${rootFontSize} transcript horizontal overflow`).toBeLessThanOrEqual(
      metrics.transcriptClientWidth,
    );
    expect(metrics.panelScrollWidth, `${rootFontSize} panel horizontal overflow`).toBeLessThanOrEqual(
      metrics.panelClientWidth,
    );
    expect(metrics.docScrollWidth, `${rootFontSize} document horizontal overflow`).toBeLessThanOrEqual(
      metrics.docClientWidth,
    );

    for (const bounds of metrics.buttonBounds) {
      expect(bounds.left).toBeGreaterThanOrEqual(metrics.scrollerLeft - 1);
      expect(bounds.right).toBeLessThanOrEqual(metrics.scrollerRight + 1);
      expect(bounds.width).toBeGreaterThan(0);
    }

    if (scale === 1) {
      expect(metrics.firstWordRect).not.toBeNull();
      expect(metrics.firstButtonRect).not.toBeNull();
      expect(metrics.firstButtonRect.left).toBeGreaterThanOrEqual(metrics.firstWordRect.right - 1);
      expect(metrics.firstButtonRect.top).toBeLessThan(metrics.firstWordRect.bottom);
    }
    if (scale === 2) {
      expect(metrics.firstWordRect).not.toBeNull();
      expect(metrics.firstButtonRect).not.toBeNull();
      expect(metrics.firstButtonRect.top).toBeGreaterThan(metrics.firstWordRect.top);
      expect(metrics.secondButtonRect.height).toBeGreaterThan(22 * scale * 1.5);
    }

    await expect(lines.nth(0).locator("button.mx-reading-source")).toBeVisible();
    await expect(lines.nth(1).locator("button.mx-reading-source")).toBeVisible();
    expect(await transcript.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
  }
});
