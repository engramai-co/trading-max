import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement as el } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtHeader,
  ChainOfThoughtStep,
} from "./chain-of-thought";
import { Loader } from "./loader";
import { Shimmer } from "./shimmer";

describe("AI Elements Base UI primitives", () => {
  it("renders Loader with motion-safe spinning icon and static reduced-motion icon", () => {
    const html = renderToStaticMarkup(el(Loader, { size: 16 }));
    expect(html).toContain('data-slot="ai-loader"');
    expect(html).toContain('aria-hidden="true"');
    expect(html).toContain("motion-safe:animate-assistant-spin");
    expect(html).toContain("motion-reduce:hidden");
    expect(html).toContain("motion-reduce:inline-block");
  });

  it("renders Shimmer with pure CSS class and optional duration variable", () => {
    const basic = renderToStaticMarkup(el(Shimmer, { as: "span", children: "核对来源…" }));
    expect(basic).toContain("<span");
    expect(basic).toContain('data-slot="ai-shimmer"');
    expect(basic).toContain("mx-assistant-shimmer");
    expect(basic).toContain("核对来源…");

    const custom = renderToStaticMarkup(
      el(Shimmer, { as: "span", duration: 2.2, children: "Verifying sources…" }),
    );
    expect(custom).toContain("--mx-shimmer-duration:2.2s");
    expect(custom).toContain("Verifying sources…");
  });

  it("renders ChainOfThought on Base UI Collapsible and ChainOfThoughtStep across all statuses", () => {
    const tree = renderToStaticMarkup(
      el(
        ChainOfThought,
        { defaultOpen: true },
        el(ChainOfThoughtHeader, null, "工作过程"),
        el(
          ChainOfThoughtContent,
          null,
          el(
            "ol",
            { role: "list" },
            el(ChainOfThoughtStep, {
              as: "li",
              status: "running",
              shimmer: true,
              animate: true,
              icon: el(Loader),
              label: "读取账户记录",
              description: "ISA",
              meta: el("span", null, "进行中"),
            }),
            el(ChainOfThoughtStep, {
              as: "li",
              status: "complete",
              label: "核对区间收益",
              meta: el("span", null, "已完成"),
            }),
            el(ChainOfThoughtStep, {
              as: "li",
              status: "recovered",
              label: "对比基准回报",
              meta: el("span", null, "已恢复"),
            }),
            el(ChainOfThoughtStep, {
              as: "li",
              status: "failed",
              label: "检查数据状态",
              meta: el("span", null, "失败"),
            }),
            el(ChainOfThoughtStep, {
              as: "li",
              status: "unavailable",
              label: "读取相关报道",
              meta: el("span", null, "暂不可用"),
            }),
          ),
        ),
      ),
    );
    expect(tree).toContain('data-slot="chain-of-thought"');
    expect(tree).toContain('data-slot="chain-of-thought-header"');
    expect(tree).toContain('data-slot="chain-of-thought-content"');
    expect(tree).toContain('data-step-status="running"');
    expect(tree).toContain('data-step-status="complete"');
    expect(tree).toContain('data-step-status="recovered"');
    expect(tree).toContain('data-step-status="failed"');
    expect(tree).toContain('data-step-status="unavailable"');
    expect(tree).toContain('data-slot="ai-shimmer"');
    expect(tree).toContain("motion-safe:animate-assistant-step-in");
    expect(tree).toContain("<small>ISA</small>");
  });

  it("gates assistant motion behind prefers-reduced-motion: no-preference and keeps Safari 16.4 fallbacks", () => {
    const themeCss = readFileSync(resolve(process.cwd(), "app/shadcn-theme.css"), "utf8");
    expect(themeCss).toContain("--animate-assistant-spin: mx-assistant-spin 650ms linear infinite;");
    expect(themeCss).toContain("--animate-assistant-answer-in: mx-assistant-answer-in 200ms cubic-bezier(0.23, 1, 0.32, 1) both;");
    expect(themeCss).toContain("--animate-assistant-step-in: mx-assistant-step-in 180ms cubic-bezier(0.23, 1, 0.32, 1) both;");
    expect(themeCss).toContain("-webkit-background-clip: text;");
    expect(themeCss).toContain("-webkit-text-fill-color: transparent;");
    expect(themeCss).toContain("@media (prefers-reduced-motion: no-preference)");
    expect(themeCss).toContain("@media (forced-colors: active)");
    expect(themeCss).toContain('.mx-assistant-answer[data-answer-enter="true"]');

    const shimmerStaticBlock = themeCss.slice(
      themeCss.indexOf(".mx-assistant-shimmer {"),
      themeCss.indexOf("@media (prefers-reduced-motion: no-preference)"),
    );
    expect(shimmerStaticBlock).toContain("color: var(--muted-foreground);");
    expect(shimmerStaticBlock).not.toContain("animation:");
    expect(shimmerStaticBlock).not.toContain("transparent");
  });
});
