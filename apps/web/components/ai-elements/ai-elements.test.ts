import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement as el } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChainOfThoughtStep } from "./chain-of-thought";
import { Loader } from "./loader";
import { Shimmer } from "./shimmer";

describe("AI Elements primitives", () => {
  it("renders Loader with motion-safe spinning icon and static reduced-motion icon", () => {
    const html = renderToStaticMarkup(el(Loader, { size: 16 }));
    expect(html).toContain('data-slot="ai-loader"');
    expect(html).toContain('aria-hidden="true"');
    expect(html).toContain("motion-safe:animate-assistant-spin");
    expect(html).toContain("motion-reduce:hidden");
    expect(html).toContain("motion-reduce:inline-block");
  });

  it("renders Shimmer with static text and an aria-hidden clipped compositor highlight layer", () => {
    const basic = renderToStaticMarkup(el(Shimmer, { as: "span", children: "核对来源…" }));
    expect(basic).toContain("<span");
    expect(basic).toContain('data-slot="ai-shimmer"');
    expect(basic).toContain("mx-assistant-shimmer");
    expect(basic).toContain("overflow-clip");
    expect(basic).toContain('data-slot="ai-shimmer-layer"');
    expect(basic).toContain('aria-hidden="true"');
    expect(basic).toContain("核对来源…");
    expect(basic.match(/核对来源…/g)).toHaveLength(1);

    const custom = renderToStaticMarkup(
      el(Shimmer, { as: "span", duration: 2.2, children: "Verifying sources…" }),
    );
    expect(custom).toContain("--mx-shimmer-duration:2.2s");
    expect(custom).toContain("Verifying sources…");
    expect(custom.match(/Verifying sources…/g)).toHaveLength(1);
  });

  it("renders ChainOfThoughtStep across all six tool statuses without an unused collapsible wrapper", () => {
    const tree = renderToStaticMarkup(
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
          status: "interrupted",
          label: "读取研究资料",
          meta: el("span", null, "已中断"),
        }),
        el(ChainOfThoughtStep, {
          as: "li",
          status: "unavailable",
          label: "读取相关报道",
          meta: el("span", null, "暂不可用"),
        }),
      ),
    );
    expect(tree).toContain('data-step-status="running"');
    expect(tree).toContain('data-step-status="complete"');
    expect(tree).toContain('data-step-status="recovered"');
    expect(tree).toContain('data-step-status="failed"');
    expect(tree).toContain('data-step-status="interrupted"');
    expect(tree).toContain('data-step-status="unavailable"');
    expect(tree).toContain('data-slot="ai-shimmer"');
    expect(tree).toContain("motion-safe:animate-assistant-step-in");
    expect(tree).toContain("<small>ISA</small>");
  });

  it("keeps shimmer text static, animates only compositor transform on the highlight layer, and gates motion behind prefers-reduced-motion", () => {
    const themeCss = readFileSync(resolve(process.cwd(), "app/shadcn-theme.css"), "utf8");
    expect(themeCss).toContain("--animate-assistant-spin: mx-assistant-spin 650ms linear infinite;");
    expect(themeCss).toContain("--animate-assistant-answer-in: mx-assistant-answer-in 200ms cubic-bezier(0.23, 1, 0.32, 1) both;");
    expect(themeCss).toContain("--animate-assistant-step-in: mx-assistant-step-in 180ms cubic-bezier(0.23, 1, 0.32, 1) both;");
    expect(themeCss).toContain("@media (prefers-reduced-motion: no-preference)");
    expect(themeCss).toContain("@media (forced-colors: active)");
    expect(themeCss).toContain('.mx-assistant-answer[data-answer-enter="true"]');

    const keyframeStart = themeCss.indexOf("@keyframes mx-assistant-shimmer");
    const keyframeEnd = themeCss.indexOf("@keyframes mx-assistant-answer-in");
    const shimmerKeyframe = themeCss.slice(keyframeStart, keyframeEnd);
    expect(shimmerKeyframe).toContain("transform: translateX(-100%);");
    expect(shimmerKeyframe).toContain("transform: translateX(100%);");
    expect(shimmerKeyframe).not.toContain("background-position");

    const shimmerSection = themeCss.slice(themeCss.indexOf(".mx-assistant-shimmer {"));
    expect(shimmerSection).not.toContain("background-position");
    expect(shimmerSection).not.toContain("background-clip: text");
    expect(shimmerSection).not.toContain("-webkit-text-fill-color");

    const shimmerStaticBlock = themeCss.slice(
      themeCss.indexOf(".mx-assistant-shimmer {"),
      themeCss.indexOf("@media (prefers-reduced-motion: no-preference)"),
    );
    expect(shimmerStaticBlock).toContain("color: var(--muted-foreground);");
    expect(shimmerStaticBlock).toContain(".mx-assistant-shimmer-layer");
    expect(shimmerStaticBlock).toContain("display: none;");
    expect(shimmerStaticBlock).not.toContain("animation:");
  });
});
