import { readUIMessageStream, type UIMessage, type UIMessageChunk } from "ai";
import { describe, expect, it } from "vitest";
import { displayTurns } from "./evidence";
import {
  extractWorkSteps,
  resolveToolStepStatus,
  stepStatusLabel,
  toolProgressLabel,
  toolStepLabel,
} from "./work-steps";

describe("visible work step mapping", () => {
  it("maps known tool calls to short Chinese/English labels without leaking payloads", () => {
    expect(toolStepLabel("portfolio_overview", "zh")).toBe("读取账户记录");
    expect(toolStepLabel("portfolio_overview", "en")).toBe("Read account records");
    expect(toolStepLabel("period_performance", "zh")).toBe("核对区间收益");
    expect(toolStepLabel("period_performance", "en")).toBe("Check period performance");
    expect(toolStepLabel("unknown_internal_provider_tool", "zh")).toBe("读取工作区数据");
    expect(toolStepLabel("unknown_internal_provider_tool", "en")).toBe("Read workspace data");
    expect(toolProgressLabel("读取账户记录", "zh")).toBe("读取账户记录…");
    expect(toolProgressLabel("Read account records", "en")).toBe("Reading account records…");
    expect(toolProgressLabel("Check period performance", "en")).toBe("Checking period performance…");
    expect(toolProgressLabel("Compare benchmarks", "en")).toBe("Comparing benchmarks…");
    expect(toolProgressLabel("Split holding FX effect", "en")).toBe("Splitting holding FX effect…");
  });

  it("tracks running, complete, failed, and unavailable states while streaming and after completion", () => {
    const message: UIMessage = {
      id: "a1",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "c1",
          toolName: "portfolio_overview",
          state: "output-available",
          input: { args: { scope: "isa" } },
          output: { status: "ok", evidence_id: "ev_1", data: { total_value_gbp: 999 } },
        },
        {
          type: "dynamic-tool",
          toolCallId: "c2",
          toolName: "period_performance",
          state: "input-available",
          input: { args: { range: "3M" } },
        },
        {
          type: "dynamic-tool",
          toolCallId: "c3",
          toolName: "compare_benchmarks",
          state: "output-available",
          input: {},
          output: { status: "unavailable", evidence_id: "ev_3" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "c4",
          toolName: "data_freshness",
          state: "output-error",
          input: {},
          errorText: "secret internal traceback",
        },
      ],
    };

    const liveZh = extractWorkSteps(message, true, "zh");
    expect(liveZh).toEqual([
      { id: "c1", label: "读取账户记录", detail: "ISA", status: "complete" },
      { id: "c2", label: "核对区间收益", detail: "3M", status: "running" },
      { id: "c3", label: "对比基准回报", status: "unavailable" },
      { id: "c4", label: "检查数据状态", status: "failed" },
    ]);
    const serialized = JSON.stringify(liveZh);
    expect(serialized).not.toContain("portfolio_overview");
    expect(serialized).not.toContain("secret internal traceback");
    expect(serialized).not.toContain("999");

    const settledEn = extractWorkSteps(message, false, "en");
    expect(settledEn[1]).toEqual({
      id: "c2",
      label: "Check period performance",
      detail: "3M",
      status: "unavailable",
    });
    expect(stepStatusLabel("running", "zh")).toBe("进行中");
    expect(stepStatusLabel("running", "en")).toBe("Running");
    expect(stepStatusLabel("awaiting_approval", "zh")).toBe("等待确认");
    expect(stepStatusLabel("awaiting_approval", "en")).toBe("Awaiting confirmation");
    expect(stepStatusLabel("complete", "zh")).toBe("已完成");
    expect(stepStatusLabel("complete", "en")).toBe("Complete");
    expect(stepStatusLabel("recovered", "zh")).toBe("已恢复");
    expect(stepStatusLabel("recovered", "en")).toBe("Recovered");
    expect(stepStatusLabel("failed", "zh")).toBe("失败");
    expect(stepStatusLabel("failed", "en")).toBe("Failed");
    expect(stepStatusLabel("interrupted", "zh")).toBe("已中断");
    expect(stepStatusLabel("interrupted", "en")).toBe("Interrupted");
    expect(stepStatusLabel("unavailable", "zh")).toBe("暂不可用");
    expect(stepStatusLabel("unavailable", "en")).toBe("Unavailable");
  });

  it("never infers recovery across different call IDs even for same tool, ticker, view, cursor, or window", () => {
    const sameBatchParallel: UIMessage = {
      id: "a_parallel",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_fail",
          toolName: "read_research_lens",
          state: "output-error",
          input: { args: { ticker: "AAA", lens: "overview" } },
          errorText: "timeout",
        },
        {
          type: "dynamic-tool",
          toolCallId: "bbb_ok",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "BBB", lens: "overview" } },
          output: { status: "ok", evidence_id: "ev_bbb", data: { ticker: "BBB" } },
        },
      ],
    };

    expect(extractWorkSteps(sameBatchParallel, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["aaa_fail", "failed"],
      ["bbb_ok", "complete"],
    ]);

    const outOfOrderStreaming: UIMessage = {
      id: "a_ooo",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_1",
          toolName: "read_research_lens",
          state: "input-available",
          input: { args: { ticker: "AAA", lens: "overview" } },
        },
        {
          type: "dynamic-tool",
          toolCallId: "bbb_1",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "BBB", lens: "overview" } },
          output: { status: "ok", evidence_id: "ev_bbb", data: { ticker: "BBB" } },
        },
      ],
    };
    expect(extractWorkSteps(outOfOrderStreaming, true, "zh").map(step => [step.id, step.status])).toEqual([
      ["aaa_1", "running"],
      ["bbb_1", "complete"],
    ]);

    const afterAaaFailed: UIMessage = {
      ...outOfOrderStreaming,
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_1",
          toolName: "read_research_lens",
          state: "output-error",
          input: { args: { ticker: "AAA", lens: "overview" } },
          errorText: "unavailable",
        },
        outOfOrderStreaming.parts[2],
      ],
    };
    expect(extractWorkSteps(afterAaaFailed, true, "zh").map(step => [step.id, step.status])).toEqual([
      ["aaa_1", "failed"],
      ["bbb_1", "complete"],
    ]);

    const crossViewAndCursorDifferentIds: UIMessage = {
      id: "a_cross",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_fundamentals_fail",
          toolName: "read_research_lens",
          state: "output-error",
          input: { args: { ticker: "AAA", lens: "fundamentals" } },
          errorText: "timeout",
        },
        {
          type: "dynamic-tool",
          toolCallId: "cal_page2_fail",
          toolName: "upcoming_events",
          state: "output-error",
          input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31", cursor: 10 } },
          errorText: "timeout",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_technical_ok",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "AAA", lens: "technical" } },
          output: { status: "ok", evidence_id: "ev_aaa_tech", data: { ticker: "AAA" } },
        },
        {
          type: "dynamic-tool",
          toolCallId: "cal_page1_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31", cursor: 0 } },
          output: { status: "ok", evidence_id: "ev_cal_p1" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "cal_page2_new_id_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31", cursor: 10 } },
          output: { status: "ok", evidence_id: "ev_cal_p2" },
        },
      ],
    };
    expect(extractWorkSteps(crossViewAndCursorDifferentIds, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["aaa_fundamentals_fail", "failed"],
      ["cal_page2_fail", "failed"],
      ["aaa_technical_ok", "complete"],
      ["cal_page1_ok", "complete"],
      ["cal_page2_new_id_ok", "complete"],
    ]);

    const crossMonthAndIdenticalArgsDifferentIds: UIMessage = {
      id: "a_diff_ids",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_fail",
          toolName: "upcoming_events",
          state: "output-error",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          errorText: "calendar_unavailable",
        },
        {
          type: "dynamic-tool",
          toolCallId: "call_bad",
          toolName: "period_performance",
          state: "output-error",
          input: { wrong: 1 },
          errorText: "validation_error",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "dec_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31" } },
          output: { status: "ok", evidence_id: "ev_dec" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "nov_other_id",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_nov" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "call_good",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { scope: "isa", range: "1M" } },
          output: { status: "ok", evidence_id: "ev_pp" },
        },
      ],
    };
    expect(extractWorkSteps(crossMonthAndIdenticalArgsDifferentIds, false, "en").map(step => [step.id, step.status])).toEqual([
      ["nov_fail", "failed"],
      ["call_bad", "failed"],
      ["dec_ok", "complete"],
      ["nov_other_id", "complete"],
      ["call_good", "complete"],
    ]);
  });

  it("marks recovered only when the exact same toolCallId fails and later succeeds", () => {
    const sameCallIdMultiPart: UIMessage = {
      id: "a_same_id",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_1",
          toolName: "period_performance",
          state: "output-error",
          input: { args: { scope: "isa", range: "3M" } },
          errorText: "transient_timeout",
        },
        {
          type: "dynamic-tool",
          toolCallId: "call_2",
          toolName: "portfolio_overview",
          state: "output-error",
          input: { args: { scope: "isa" } },
          errorText: "transient_timeout",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_1",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { scope: "isa", range: "3M" } },
          output: { status: "ok", evidence_id: "ev_pp" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "call_3",
          toolName: "portfolio_overview",
          state: "output-available",
          input: { args: { scope: "isa" } },
          output: { status: "ok", evidence_id: "ev_ov" },
        },
      ],
    };
    expect(extractWorkSteps(sameCallIdMultiPart, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["call_1", "recovered"],
      ["call_2", "failed"],
      ["call_3", "complete"],
    ]);

    const retryingInProgress: UIMessage = {
      id: "a_retrying",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_1",
          toolName: "period_performance",
          state: "output-error",
          input: { args: { scope: "isa", range: "3M" } },
          errorText: "transient_timeout",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_1",
          toolName: "period_performance",
          state: "input-available",
          input: { args: { scope: "isa", range: "3M" } },
        },
      ],
    };
    expect(extractWorkSteps(retryingInProgress, true, "zh").map(step => [step.id, step.status])).toEqual([
      ["call_1", "running"],
    ]);

    const inPlaceSameCallId: UIMessage = {
      id: "a_inplace",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "call_inplace",
          toolName: "portfolio_overview",
          state: "output-available",
          input: { args: { scope: "isa" } },
          output: { status: "ok", evidence_id: "ev_ov" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "call_other",
          toolName: "portfolio_overview",
          state: "output-available",
          input: { args: { scope: "isa" } },
          output: { status: "ok", evidence_id: "ev_ov2" },
        },
      ],
    };
    expect(
      extractWorkSteps(inPlaceSameCallId, false, "zh", "Europe/London", new Set(["call_inplace"])).map(step => [
        step.id,
        step.status,
      ]),
    ).toEqual([
      ["call_inplace", "recovered"],
      ["call_other", "complete"],
    ]);

    const deniedThenAvailable = {
      id: "a_denied",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "call_denied",
          toolName: "portfolio_overview",
          state: "output-denied",
          input: {},
        },
        {
          type: "dynamic-tool",
          toolCallId: "call_denied",
          toolName: "portfolio_overview",
          state: "output-available",
          input: {},
          output: { status: "ok", evidence_id: "ev_d" },
        },
      ],
    } as unknown as UIMessage;
    expect(extractWorkSteps(deniedThenAvailable, false, "en").map(step => [step.id, step.status])).toEqual([
      ["call_denied", "complete"],
    ]);

    const historyDifferentCallIds = [
      { id: "u1", role: "user", parts: [{ type: "text", text: "Check AAA and BBB" }] },
      {
        id: "m1",
        role: "assistant",
        parts: [
          {
            type: "tool-read_research_lens",
            toolCallId: "c1",
            state: "output-error",
            input: { ticker: "AAA" },
            errorText: "error",
            providerExecuted: false,
            callProviderMetadata: { pydantic_ai: { outcome: "retried" } },
          },
          {
            type: "tool-read_research_lens",
            toolCallId: "c2",
            state: "output-available",
            input: { ticker: "BBB" },
            output: { status: "ok", data: { ticker: "BBB" } },
            providerExecuted: false,
          },
        ],
      },
      {
        id: "m2",
        role: "assistant",
        parts: [
          {
            type: "tool-read_research_lens",
            toolCallId: "c3",
            state: "output-available",
            input: { ticker: "AAA", lens: "technical" },
            output: { status: "ok", data: { ticker: "AAA" } },
            providerExecuted: false,
          },
        ],
      },
      {
        id: "m3",
        role: "assistant",
        parts: [{ type: "text", text: "Done" }],
      },
    ] as unknown as UIMessage[];
    const mergedDifferent = displayTurns(historyDifferentCallIds);
    expect(extractWorkSteps(mergedDifferent[1], false, "zh").map(step => [step.id, step.status])).toEqual([
      ["c1", "failed"],
      ["c2", "complete"],
      ["c3", "complete"],
    ]);

    const historySameCallId = [
      { id: "u2", role: "user", parts: [{ type: "text", text: "Check AAA" }] },
      {
        id: "m1",
        role: "assistant",
        parts: [
          {
            type: "tool-read_research_lens",
            toolCallId: "c_same",
            state: "output-error",
            input: { ticker: "AAA" },
            errorText: "error",
            providerExecuted: false,
            callProviderMetadata: { pydantic_ai: { outcome: "retried" } },
          },
        ],
      },
      {
        id: "m2",
        role: "assistant",
        parts: [
          {
            type: "tool-read_research_lens",
            toolCallId: "c_same",
            state: "output-available",
            input: { ticker: "AAA" },
            output: { status: "ok", data: { ticker: "AAA" } },
            providerExecuted: false,
          },
        ],
      },
    ] as unknown as UIMessage[];
    const mergedSame = displayTurns(historySameCallId);
    expect(extractWorkSteps(mergedSame[1], false, "zh").map(step => [step.id, step.status])).toEqual([
      ["c_same", "recovered"],
    ]);

    expect(
      resolveToolStepStatus({
        partState: "output-available",
        output: { status: "error" },
        streaming: false,
      }),
    ).toBe("failed");
    expect(
      resolveToolStepStatus({
        partState: "output-available",
        output: { status: "ok" },
        streaming: false,
        sameCallRetried: true,
      }),
    ).toBe("recovered");
    expect(
      resolveToolStepStatus({
        partState: "output-available",
        output: { status: "ok", recovered: true },
        streaming: false,
      }),
    ).toBe("complete");
  });

  it("maps Pydantic AI v7 serialized interrupted tool metadata to interrupted on history reload", () => {
    const serializedInterruptedHistory = [
      {
        id: "5860df39-42e5-5cec-8d5d-1d6b1ee8943a",
        role: "assistant",
        metadata: { pydantic_ai: { timestamp: "2026-12-08T15:10:21.675226Z" } },
        parts: [
          {
            type: "tool-period_performance",
            toolCallId: "c_int",
            state: "output-available",
            input: { scope: "isa" },
            output: "Interrupted",
            providerExecuted: false,
            callProviderMetadata: { pydantic_ai: { outcome: "interrupted" } },
          },
        ],
      },
    ] as unknown as UIMessage[];

    const stepsZh = extractWorkSteps(serializedInterruptedHistory[0], false, "zh");
    expect(stepsZh).toEqual([
      {
        id: "c_int",
        label: "核对区间收益",
        detail: "ISA",
        status: "interrupted",
      },
    ]);
    expect(stepStatusLabel(stepsZh[0].status, "zh")).toBe("已中断");
    expect(stepStatusLabel(stepsZh[0].status, "en")).toBe("Interrupted");
  });

  it("shows the same skipped step in a live tool-input-error and a saved tool output", async () => {
    const providerMetadata = { pydantic_ai: { outcome: "skipped" } };
    const input = { scope: "isa" };
    const stream = new ReadableStream<UIMessageChunk>({
      start(controller) {
        controller.enqueue({
          type: "tool-input-error",
          toolCallId: "c_skip",
          toolName: "period_performance",
          input,
          errorText: "Tool not executed - a final result was already processed.",
          providerMetadata,
        });
        controller.close();
      },
    });
    const reader = readUIMessageStream({ stream, terminateOnError: true }).getReader();
    const { value: live } = await reader.read();
    expect((await reader.read()).done).toBe(true);
    const reloaded: UIMessage = {
      id: "saved",
      role: "assistant",
      parts: [{
        type: "tool-period_performance",
        toolCallId: "c_skip",
        state: "output-available",
        input,
        output: "Tool not executed - a final result was already processed.",
        callProviderMetadata: providerMetadata,
      }],
    };
    const steps = extractWorkSteps(live, true, "zh", undefined, new Set(["c_skip"]));
    expect(steps).toEqual([{ id: "c_skip", label: "核对区间收益", detail: "ISA", status: "skipped" }]);
    expect(steps).toEqual(extractWorkSteps(reloaded, false, "zh"));
    expect(stepStatusLabel(steps[0].status, "zh")).toBe("已跳过");
    expect(stepStatusLabel(steps[0].status, "en")).toBe("Skipped");
  });

  it("maps requires-action and active approval-requested tools to awaiting_approval without hiding errors or expired history", () => {
    expect(
      resolveToolStepStatus({ partState: "requires-action", streaming: false, approvalDecision: "approved" }),
    ).toBe("confirmed");
    expect(
      resolveToolStepStatus({ partState: "requires-action", streaming: false, approvalDecision: "declined" }),
    ).toBe("declined");
    expect(
      resolveToolStepStatus({ partState: "requires-action", streaming: false, approvalDecision: "closed" }),
    ).toBe("interrupted");
    expect(
      resolveToolStepStatus({ partState: "running", streaming: true, approvalDecision: "approved" }),
    ).toBe("running");
    expect(
      resolveToolStepStatus({
        partState: "output-available",
        streaming: false,
        output: { status: "ok" },
        approvalDecision: "approved",
      }),
    ).toBe("complete");
    expect(stepStatusLabel("confirmed", "zh")).toBe("已确认");
    expect(stepStatusLabel("declined", "en")).toBe("Declined");
    expect(
      resolveToolStepStatus({
        partState: "requires-action",
        streaming: false,
      }),
    ).toBe("awaiting_approval");
    expect(
      resolveToolStepStatus({
        partState: "requires-action",
        streaming: false,
        awaitingApproval: true,
      }),
    ).toBe("awaiting_approval");
    expect(
      resolveToolStepStatus({
        partState: "requires-action",
        isError: true,
        streaming: false,
        awaitingApproval: true,
      }),
    ).toBe("failed");
    expect(
      resolveToolStepStatus({
        partState: "approval-requested",
        streaming: true,
      }),
    ).toBe("awaiting_approval");
    expect(
      resolveToolStepStatus({
        partState: "approval-requested",
        streaming: false,
      }),
    ).toBe("unavailable");

    const approvalPaused: UIMessage = {
      id: "a_approval_pause",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "call_gate",
          toolName: "portfolio_overview",
          state: "approval-requested",
          input: { args: { scope: "isa" } },
          approval: { id: "appr_1" },
        },
      ],
    };
    expect(extractWorkSteps(approvalPaused, true, "zh")).toEqual([
      {
        id: "call_gate",
        label: "读取账户记录",
        detail: "ISA",
        status: "awaiting_approval",
      },
    ]);
    expect(extractWorkSteps(approvalPaused, false, "en")).toEqual([
      {
        id: "call_gate",
        label: "Read account records",
        detail: "ISA",
        status: "unavailable",
      },
    ]);
  });

  it("maps completed intent tool calls by receipt evidence_kind while keeping running intent steps generic", () => {
    expect(toolStepLabel("read_portfolio", "zh")).toBe("读取工作区数据");
    expect(toolStepLabel("read_portfolio", "en")).toBe("Read workspace data");
    expect(toolStepLabel("read_portfolio", "zh", { evidence_kind: "portfolio_overview" })).toBe("读取账户记录");
    expect(toolStepLabel("read_portfolio", "en", { evidence_kind: "portfolio_overview" })).toBe("Read account records");
    expect(toolStepLabel("read_portfolio", "zh", { evidence_kind: "list_holdings" })).toBe("读取持仓明细");
    expect(toolStepLabel("read_portfolio", "en", { evidence_kind: "list_holdings" })).toBe("Read holdings");
    expect(toolStepLabel("read_selected_card", "zh", { evidence_kind: "selected_money" })).toBe("核对所选区间盈亏");
    expect(toolStepLabel("read_selected_card", "en", { evidence_kind: "selected_money" })).toBe("Check selected period P&L");
    expect(toolStepLabel("portfolio_overview", "zh", { evidence_kind: "unknown_operation" })).toBe("读取账户记录");
    expect(toolStepLabel("read_portfolio", "en", { evidence_kind: "unknown_operation" })).toBe("Read workspace data");

    const message: UIMessage = {
      id: "a_intent",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "i1",
          toolName: "read_portfolio",
          state: "output-available",
          input: { view: "overview", scope: "isa" },
          output: {
            status: "ok",
            evidence_id: "ev_ov",
            evidence_kind: "portfolio_overview",
            tool: "read_portfolio",
            view: "overview",
            scope: "isa",
            data: { total_value_gbp: 999 },
          },
        },
        {
          type: "dynamic-tool",
          toolCallId: "i2",
          toolName: "read_portfolio",
          state: "output-available",
          input: { view: "holdings", scope: "isa" },
          output: {
            status: "ok",
            evidence_id: "ev_hold",
            evidence_kind: "list_holdings",
            tool: "read_portfolio",
            view: "holdings",
            scope: "isa",
          },
        },
        {
          type: "dynamic-tool",
          toolCallId: "i3",
          toolName: "read_performance",
          state: "output-available",
          input: { view: "benchmarks", scope: "isa" },
          output: {
            status: "unavailable",
            evidence_id: "ev_bm",
            evidence_kind: "compare_benchmarks",
            tool: "read_performance",
            view: "benchmarks",
            scope: "isa",
          },
        },
        {
          type: "dynamic-tool",
          toolCallId: "i4",
          toolName: "read_price_moments",
          state: "output-available",
          input: { view: "since_trade", ticker: "SYNT" },
          output: {
            status: "ok",
            evidence_id: "ev_pos",
            evidence_kind: "research_position",
            tool: "read_price_moments",
            view: "since_trade",
            data: { ticker: "SYNT" },
          },
        },
        {
          type: "dynamic-tool",
          toolCallId: "i5",
          toolName: "read_selected_card",
          state: "output-available",
          input: { view: "selected_money" },
          output: {
            status: "ok",
            evidence_id: "ev_sel",
            evidence_kind: "selected_money",
            tool: "read_selected_card",
            view: "selected_money",
          },
        },
        {
          type: "dynamic-tool",
          toolCallId: "i6",
          toolName: "read_exposure",
          state: "input-available",
          input: { dimension: "country" },
        },
      ],
    };

    const liveZh = extractWorkSteps(message, true, "zh");
    expect(liveZh).toEqual([
      { id: "i1", label: "读取账户记录", detail: "ISA", status: "complete" },
      { id: "i2", label: "读取持仓明细", detail: "ISA", status: "complete" },
      { id: "i3", label: "对比基准回报", detail: "ISA", status: "unavailable" },
      { id: "i4", label: "核对证券走势与持仓", source: "行情", detail: "SYNT", status: "complete" },
      { id: "i5", label: "核对所选区间盈亏", status: "complete" },
      { id: "i6", label: "读取工作区数据", status: "running" },
    ]);
    const serialized = JSON.stringify(liveZh);
    expect(serialized).not.toContain("read_portfolio");
    expect(serialized).not.toContain("portfolio_overview");
    expect(serialized).not.toContain("999");

    const liveEn = extractWorkSteps(message, true, "en");
    expect(liveEn).toEqual([
      { id: "i1", label: "Read account records", detail: "ISA", status: "complete" },
      { id: "i2", label: "Read holdings", detail: "ISA", status: "complete" },
      { id: "i3", label: "Compare benchmarks", detail: "ISA", status: "unavailable" },
      { id: "i4", label: "Check security price and position", source: "Prices", detail: "SYNT", status: "complete" },
      { id: "i5", label: "Check selected period P&L", status: "complete" },
      { id: "i6", label: "Read workspace data", status: "running" },
    ]);
  });
});
