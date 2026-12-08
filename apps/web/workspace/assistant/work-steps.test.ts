import type { UIMessage } from "ai";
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

  it("never marks a parallel sibling for another subject or out-of-order return as recovered", () => {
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

    const nextBatchDifferentSubject: UIMessage = {
      id: "a_diff",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_fail",
          toolName: "read_research_lens",
          state: "output-error",
          input: { args: { ticker: "AAA", lens: "overview" } },
          errorText: "missing",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "bbb_next",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "BBB", lens: "overview" } },
          output: { status: "ok", evidence_id: "ev_bbb", data: { ticker: "BBB" } },
        },
      ],
    };
    expect(extractWorkSteps(nextBatchDifferentSubject, false, "en").map(step => [step.id, step.status])).toEqual([
      ["aaa_fail", "failed"],
      ["bbb_next", "complete"],
    ]);
  });

  it("marks only the correlated retry as recovered across view/parameter corrections, call IDs, and history reload", () => {
    const correctedView: UIMessage = {
      id: "a_view",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_bad_lens",
          toolName: "read_research_lens",
          state: "output-error",
          input: { args: { ticker: "AAA", lens: "options" } },
          errorText: "lens_unavailable",
        },
        {
          type: "dynamic-tool",
          toolCallId: "bbb_same_batch",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "BBB", lens: "overview" } },
          output: { status: "ok", evidence_id: "ev_bbb", data: { ticker: "BBB" } },
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "aaa_retry_lens",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "AAA", lens: "technical" } },
          output: { status: "ok", evidence_id: "ev_aaa", data: { ticker: "AAA" } },
        },
        {
          type: "dynamic-tool",
          toolCallId: "ccc_new",
          toolName: "read_research_lens",
          state: "output-available",
          input: { args: { ticker: "CCC", lens: "overview" } },
          output: { status: "ok", evidence_id: "ev_ccc", data: { ticker: "CCC" } },
        },
      ],
    };
    expect(extractWorkSteps(correctedView, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["aaa_bad_lens", "failed"],
      ["bbb_same_batch", "complete"],
      ["aaa_retry_lens", "recovered"],
      ["ccc_new", "complete"],
    ]);

    const correctedInputError: UIMessage = {
      id: "a_input_err",
      role: "assistant",
      parts: [
        { type: "step-start" },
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
          toolCallId: "call_good",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { scope: "isa", range: "1M" } },
          output: { status: "ok", evidence_id: "ev_pp" },
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_later",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { scope: "invest", range: "1M" } },
          output: { status: "ok", evidence_id: "ev_pp2" },
        },
      ],
    };
    expect(extractWorkSteps(correctedInputError, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["call_bad", "failed"],
      ["call_good", "recovered"],
      ["call_later", "complete"],
    ]);

    const explicitCallIdRetry: UIMessage = {
      id: "a_explicit",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "fail_1",
          toolName: "list_holdings",
          state: "output-error",
          input: { args: { scope: "isa" } },
          errorText: "transient",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "retry_by_id",
          toolName: "list_holdings",
          state: "output-available",
          input: { args: { scope: "broker_total" } },
          output: { status: "ok", retry_of: "fail_1", evidence_id: "ev_hl" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "explicit_flag",
          toolName: "portfolio_overview",
          state: "output-available",
          input: {},
          output: { status: "ok", recovered: true, evidence_id: "ev_ov" },
        },
      ],
    };
    expect(extractWorkSteps(explicitCallIdRetry, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["fail_1", "failed"],
      ["retry_by_id", "recovered"],
      ["explicit_flag", "recovered"],
    ]);

    const historyMessages = [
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
    const mergedTurns = displayTurns(historyMessages);
    expect(extractWorkSteps(mergedTurns[1], false, "zh").map(step => [step.id, step.status])).toEqual([
      ["c1", "failed"],
      ["c2", "complete"],
      ["c3", "recovered"],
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
        output: { status: "recovered" },
        streaming: false,
      }),
    ).toBe("recovered");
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

  it("includes calendar window and query parameters in recovery identity and consumes only one confirmed failure", () => {
    const crossMonthCalendar: UIMessage = {
      id: "a_cal",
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
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "dec_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-12-01", end: "2026-12-31" } },
          output: { status: "ok", evidence_id: "ev_dec" },
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_retry",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_nov" },
        },
      ],
    };
    expect(extractWorkSteps(crossMonthCalendar, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["nov_fail", "failed"],
      ["dec_ok", "complete"],
      ["nov_retry", "recovered"],
    ]);

    const differentMarketAndRange: UIMessage = {
      id: "a_mkt_range",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "us_cal_fail",
          toolName: "upcoming_events",
          state: "output-error",
          input: { args: { scope: "isa", market: "US", start: "2026-11-01", end: "2026-11-30" } },
          errorText: "missing",
        },
        {
          type: "dynamic-tool",
          toolCallId: "pp_3m_fail",
          toolName: "period_performance",
          state: "output-error",
          input: { args: { scope: "isa", range: "3M" } },
          errorText: "missing",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "jp_cal_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", market: "JP", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_jp" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "pp_1y_ok",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { scope: "isa", range: "1Y" } },
          output: { status: "ok", evidence_id: "ev_1y" },
        },
      ],
    };
    expect(extractWorkSteps(differentMarketAndRange, false, "en").map(step => [step.id, step.status])).toEqual([
      ["us_cal_fail", "failed"],
      ["pp_3m_fail", "failed"],
      ["jp_cal_ok", "complete"],
      ["pp_1y_ok", "complete"],
    ]);

    const reversedWindowCorrected = {
      id: "a_rev",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "cal_reversed",
          toolName: "upcoming_events",
          state: "input-error",
          input: { args: { scope: "isa", start: "2026-11-30", end: "2026-11-01" } },
          errorText: "ordered_window",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "cal_fixed",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_fixed" },
        },
      ],
    } as unknown as UIMessage;
    expect(extractWorkSteps(reversedWindowCorrected, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["cal_reversed", "failed"],
      ["cal_fixed", "recovered"],
    ]);

    const ambiguousMultiFailure: UIMessage = {
      id: "a_ambig",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_fail_1",
          toolName: "upcoming_events",
          state: "output-error",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          errorText: "timeout_1",
        },
        {
          type: "dynamic-tool",
          toolCallId: "nov_fail_2",
          toolName: "upcoming_events",
          state: "output-error",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          errorText: "timeout_2",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_unlinked_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_ambig" },
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_explicit_retry_1",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", retry_of: "nov_fail_1", evidence_id: "ev_r1" },
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_remaining_retry_2",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_r2" },
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "nov_extra_ok",
          toolName: "upcoming_events",
          state: "output-available",
          input: { args: { scope: "isa", start: "2026-11-01", end: "2026-11-30" } },
          output: { status: "ok", evidence_id: "ev_extra" },
        },
      ],
    };
    expect(extractWorkSteps(ambiguousMultiFailure, false, "zh").map(step => [step.id, step.status])).toEqual([
      ["nov_fail_1", "failed"],
      ["nov_fail_2", "failed"],
      ["nov_unlinked_ok", "complete"],
      ["nov_explicit_retry_1", "recovered"],
      ["nov_remaining_retry_2", "recovered"],
      ["nov_extra_ok", "complete"],
    ]);

    const ambiguousMalformed: UIMessage = {
      id: "a_ambig_bad",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "bad_1",
          toolName: "period_performance",
          state: "output-error",
          input: { wrong: 1 },
          errorText: "bad_1",
        },
        {
          type: "dynamic-tool",
          toolCallId: "bad_2",
          toolName: "period_performance",
          state: "output-error",
          input: { wrong: 2 },
          errorText: "bad_2",
        },
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "good_one",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { scope: "isa", range: "1M" } },
          output: { status: "ok", evidence_id: "ev_one" },
        },
      ],
    };
    expect(extractWorkSteps(ambiguousMalformed, false, "en").map(step => [step.id, step.status])).toEqual([
      ["bad_1", "failed"],
      ["bad_2", "failed"],
      ["good_one", "complete"],
    ]);
  });
});
