import type { UIMessage } from "ai";
import { describe, expect, it } from "vitest";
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
    expect(stepStatusLabel("unavailable", "zh")).toBe("暂不可用");
    expect(stepStatusLabel("unavailable", "en")).toBe("Unavailable");
  });

  it("marks a retrying tool call as recovered only when an earlier call to the same tool failed or output signals recovery", () => {
    const message: UIMessage = {
      id: "a2",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "fail_1",
          toolName: "period_performance",
          state: "output-error",
          input: {},
          errorText: "invalid range",
        },
        {
          type: "dynamic-tool",
          toolCallId: "other_ok",
          toolName: "portfolio_overview",
          state: "output-available",
          input: {},
          output: { status: "ok", evidence_id: "ev_ov" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "retry_ok",
          toolName: "period_performance",
          state: "output-available",
          input: { args: { range: "1M" } },
          output: { status: "ok", evidence_id: "ev_pp" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "explicit_rec",
          toolName: "list_holdings",
          state: "output-available",
          input: {},
          output: { status: "ok", recovered: true, evidence_id: "ev_hl" },
        },
      ],
    };

    const steps = extractWorkSteps(message, false, "zh");
    expect(steps.map(step => [step.id, step.status])).toEqual([
      ["fail_1", "failed"],
      ["other_ok", "complete"],
      ["retry_ok", "recovered"],
      ["explicit_rec", "recovered"],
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
});
