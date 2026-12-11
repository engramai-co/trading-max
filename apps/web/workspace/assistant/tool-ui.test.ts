import type { ToolCallMessagePartProps } from "@assistant-ui/react";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { Locale } from "@/components/locale-provider";
import { ToolStep } from "./tool-ui";

let mockLocale: Locale = "zh";

vi.mock("@/components/locale-provider", () => ({
  useLocale: () => ({ locale: mockLocale, timeZone: "Europe/London" }),
}));

function stepProps(overrides: Partial<ToolCallMessagePartProps>): ToolCallMessagePartProps {
  return {
    type: "tool-call",
    toolCallId: "call_1",
    toolName: "read_portfolio",
    args: { view: "overview", scope: "isa" },
    argsText: '{"view":"overview","scope":"isa"}',
    status: { type: "complete" },
    addResult: () => {},
    resume: () => {},
    respondToApproval: async () => {},
    ...overrides,
  };
}

describe("ToolStep label resolution", () => {
  it("uses receipt evidence_kind for completed intent tool steps and keeps running intent steps generic in zh and en", () => {
    for (const [locale, expected] of [
      ["zh", {
        running: "读取工作区数据",
        overview: "读取账户记录",
        holdings: "读取持仓明细",
        benchmarks: "对比基准回报",
        selectedMoney: "核对所选区间盈亏",
      }],
      ["en", {
        running: "Read workspace data",
        overview: "Read account records",
        holdings: "Read holdings",
        benchmarks: "Compare benchmarks",
        selectedMoney: "Check selected period P&amp;L",
      }],
    ] as const) {
      mockLocale = locale;

      const runningHtml = renderToStaticMarkup(
        createElement(ToolStep, stepProps({
          status: { type: "running" },
          result: undefined,
        })),
      );
      expect(runningHtml).toContain(expected.running);
      expect(runningHtml).toContain('data-step-status="running"');

      const overviewHtml = renderToStaticMarkup(
        createElement(ToolStep, stepProps({
          result: {
            status: "ok",
            evidence_id: "ev_ov",
            evidence_kind: "portfolio_overview",
            bound_arguments: { scope: "isa" },
          },
        })),
      );
      expect(overviewHtml).toContain(expected.overview);
      expect(overviewHtml).toContain('data-step-status="complete"');
      expect(overviewHtml).not.toContain("read_portfolio");
      expect(overviewHtml).not.toContain("portfolio_overview");

      const holdingsHtml = renderToStaticMarkup(
        createElement(ToolStep, stepProps({
          args: { view: "holdings", scope: "isa" },
          result: {
            status: "ok",
            evidence_id: "ev_hold",
            evidence_kind: "list_holdings",
            bound_arguments: { scope: "isa" },
          },
        })),
      );
      expect(holdingsHtml).toContain(expected.holdings);

      const unavailableHtml = renderToStaticMarkup(
        createElement(ToolStep, stepProps({
          toolName: "read_performance",
          args: { view: "benchmarks", scope: "isa" },
          result: {
            status: "unavailable",
            evidence_id: "ev_bm",
            evidence_kind: "compare_benchmarks",
          },
        })),
      );
      expect(unavailableHtml).toContain(expected.benchmarks);
      expect(unavailableHtml).toContain('data-step-status="unavailable"');

      const selectedHtml = renderToStaticMarkup(
        createElement(ToolStep, stepProps({
          toolName: "read_selected_card",
          args: { view: "selected_money" },
          result: {
            status: "ok",
            evidence_id: "ev_sel",
            evidence_kind: "selected_money",
          },
        })),
      );
      expect(selectedHtml).toContain(expected.selectedMoney);

      const legacyHtml = renderToStaticMarkup(
        createElement(ToolStep, stepProps({
          toolName: "portfolio_overview",
          args: { args: { scope: "isa" } },
          result: { status: "ok", evidence_id: "ev_legacy" },
        })),
      );
      expect(legacyHtml).toContain(expected.overview);
    }
  });
});
