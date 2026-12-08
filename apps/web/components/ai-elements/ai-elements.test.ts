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

  it("renders ChainOfThoughtStep across all seven tool statuses without an unused collapsible wrapper", () => {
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
        el(
          ChainOfThoughtStep,
          {
            as: "li",
            status: "awaiting_approval",
            label: "读取账户记录",
            description: "ISA",
            meta: el("span", null, "等待确认"),
          },
          el("div", null, "确认运行工具"),
        ),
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
    expect(tree).toContain('data-step-status="awaiting_approval"');
    expect(tree).toContain("等待确认");
    expect(tree).toContain("确认运行工具");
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
    expect(shimmerStaticBlock).toContain("background-color: var(--card);");
    expect(shimmerStaticBlock).toContain("isolation: isolate;");
    expect(shimmerStaticBlock).toContain(".mx-assistant-shimmer-layer");
    expect(shimmerStaticBlock).toContain("display: none;");
    expect(shimmerStaticBlock).not.toContain("animation:");
  });

  it("maintains at least 4.5:1 WCAG contrast across shimmer highlight peaks in both light and dark themes", () => {
    const themeCss = readFileSync(resolve(process.cwd(), "app/shadcn-theme.css"), "utf8");
    const parseHex = (hex: string): [number, number, number] => {
      const clean = hex.replace("#", "");
      return [
        Number.parseInt(clean.slice(0, 2), 16),
        Number.parseInt(clean.slice(2, 4), 16),
        Number.parseInt(clean.slice(4, 6), 16),
      ];
    };
    const parseRgbAlpha = (value: string): { rgb: [number, number, number]; alpha: number } => {
      const match = /rgb\(\s*(\d+)\s+(\d+)\s+(\d+)\s*\/\s*([\d.]+)\s*\)/.exec(value);
      expect(match).not.toBeNull();
      return {
        rgb: [Number(match![1]), Number(match![2]), Number(match![3])],
        alpha: Number(match![4]),
      };
    };
    const linearize = (channel: number) => {
      const s = channel / 255;
      return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const luminance = ([r, g, b]: [number, number, number]) =>
      0.2126 * linearize(r) + 0.7152 * linearize(g) + 0.0722 * linearize(b);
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
    const blendRgb = (
      backdrop: [number, number, number],
      src: [number, number, number],
      alpha: number,
      mode: string,
    ): [number, number, number] => [
      blendChannel(backdrop[0], src[0], alpha, mode),
      blendChannel(backdrop[1], src[1], alpha, mode),
      blendChannel(backdrop[2], src[2], alpha, mode),
    ];

    const darkStart = themeCss.indexOf('html[data-tm-color-scheme="dark"] {');
    const lightStart = themeCss.indexOf('html[data-tm-color-scheme="light"] {');
    const contrastStart = themeCss.indexOf("@media (prefers-contrast: more)");
    const blocks = {
      dark: themeCss.slice(darkStart, lightStart),
      light: themeCss.slice(lightStart, contrastStart),
    };

    for (const [scheme, block] of Object.entries(blocks)) {
      const cardHex = /--card:\s*(#[0-9a-fA-F]{6});/.exec(block)?.[1];
      const mutedHex = /--muted-foreground:\s*(#[0-9a-fA-F]{6});/.exec(block)?.[1];
      const sheenToken = /--mx-shimmer-sheen:\s*([^;]+);/.exec(block)?.[1];
      const blendMode = /--mx-shimmer-blend:\s*([^;]+);/.exec(block)?.[1]?.trim();

      expect(cardHex, `${scheme} --card`).toBeDefined();
      expect(mutedHex, `${scheme} --muted-foreground`).toBeDefined();
      expect(sheenToken, `${scheme} --mx-shimmer-sheen`).toBeDefined();
      expect(blendMode, `${scheme} --mx-shimmer-blend`).toMatch(/^(color-burn|color-dodge)$/);

      const bg = parseHex(cardHex!);
      const fg = parseHex(mutedHex!);
      const sheen = parseRgbAlpha(sheenToken!);

      const staticContrast = contrastRatio(fg, bg);
      expect(staticContrast, `${scheme} static contrast`).toBeGreaterThanOrEqual(4.5);

      for (const factor of [0, 0.25, 0.5, 0.75, 1]) {
        const alpha = sheen.alpha * factor;
        const blendedFg = blendRgb(fg, sheen.rgb, alpha, blendMode!);
        const blendedBg = blendRgb(bg, sheen.rgb, alpha, blendMode!);
        const ratio = contrastRatio(blendedFg, blendedBg);
        expect(ratio, `${scheme} contrast at factor ${factor}`).toBeGreaterThanOrEqual(4.5);
      }

      const peakFg = blendRgb(fg, sheen.rgb, sheen.alpha, blendMode!);
      const peakBg = blendRgb(bg, sheen.rgb, sheen.alpha, blendMode!);
      expect(contrastRatio(peakFg, peakBg), `${scheme} peak contrast improves legibility`).toBeGreaterThan(
        staticContrast,
      );
    }
  });
});
