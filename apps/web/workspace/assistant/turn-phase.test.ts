import type { UIMessage } from "ai";
import { act, createElement as el, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  captureReadingAnchor,
  handoffCompletedStatusFocus,
  handoffRetryFocus,
  isControlVisibleInContainer,
  restoreReadingAnchor,
} from "./focus";
import { AssistantStatusAnnouncer } from "./status-announcer";
import {
  hasFinalAnswerText,
  phaseAnnouncementSignal,
  resolveTurnPhase,
  type AnnouncementSignal,
} from "./turn-phase";
import { turnAnnouncementText } from "./turn-state";
import { extractWorkSteps } from "./work-steps";

const zh = (z: string) => z;
const en = (_z: string, e: string) => e;

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("assistant turn phase transitions", () => {
  it("distinguishes inter-tool waiting from final verifying across separated SSE retry steps", () => {
    const thinkingZh = resolveTurnPhase({
      streaming: true,
      steps: [],
      awaitingApproval: false,
      hasFinalText: false,
      locale: "zh",
    });
    expect(thinkingZh).toEqual({
      kind: "thinking",
      key: "thinking",
      label: "思考中…",
      announcement: "思考中…",
    });

    const thinkingEn = resolveTurnPhase({
      streaming: true,
      steps: [],
      awaitingApproval: false,
      hasFinalText: false,
      locale: "en",
    });
    expect(thinkingEn).toEqual({
      kind: "thinking",
      key: "thinking",
      label: "Thinking…",
      announcement: "Thinking…",
    });

    const step1Running: UIMessage = {
      id: "a_retry",
      role: "assistant",
      parts: [
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_bad",
          toolName: "period_performance",
          state: "input-streaming",
          input: { wrong: 1 },
        },
      ],
    };
    const step1ErrorGap: UIMessage = {
      id: "a_retry",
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
      ],
    };
    const step2Running: UIMessage = {
      id: "a_retry",
      role: "assistant",
      parts: [
        ...step1ErrorGap.parts,
        { type: "step-start" },
        {
          type: "dynamic-tool",
          toolCallId: "call_good",
          toolName: "period_performance",
          state: "input-available",
          input: { args: { scope: "isa", range: "1M" } },
        },
      ],
    };
    const step2DoneGap: UIMessage = {
      id: "a_retry",
      role: "assistant",
      parts: [
        ...step1ErrorGap.parts,
        { type: "step-start" },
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
    const step3TextStart: UIMessage = {
      id: "a_retry",
      role: "assistant",
      parts: [
        ...step2DoneGap.parts,
        { type: "step-start" },
        { type: "text", text: "" },
      ],
    };

    const sequence = [
      null,
      step1Running,
      step1ErrorGap,
      step2Running,
      step2DoneGap,
      step3TextStart,
    ].map(message =>
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(message, true, "zh"),
        awaitingApproval: false,
        hasFinalText: hasFinalAnswerText(message),
        locale: "zh",
      }),
    );

    expect(sequence.map(phase => phase?.kind)).toEqual([
      "thinking",
      "tool",
      "thinking",
      "tool",
      "thinking",
      "verifying",
    ]);
    expect(sequence[2]).toEqual({
      kind: "thinking",
      key: "thinking:between-tools",
      label: "思考中…",
      announcement: null,
    });
    expect(sequence[4]).toEqual({
      kind: "thinking",
      key: "thinking:between-tools",
      label: "思考中…",
      announcement: null,
    });
    expect(sequence[5]).toEqual({
      kind: "verifying",
      key: "verifying",
      label: "核对来源…",
      announcement: "核对来源…",
    });

    const preambleBeforeTool: UIMessage = {
      id: "a_preamble",
      role: "assistant",
      parts: [
        { type: "step-start" },
        { type: "text", text: "Checking..." },
        {
          type: "dynamic-tool",
          toolCallId: "t1",
          toolName: "portfolio_overview",
          state: "output-available",
          input: {},
          output: { status: "ok", evidence_id: "ev_1" },
        },
      ],
    };
    expect(hasFinalAnswerText(preambleBeforeTool)).toBe(false);
    expect(
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(preambleBeforeTool, true, "en"),
        awaitingApproval: false,
        hasFinalText: hasFinalAnswerText(preambleBeforeTool),
        locale: "en",
      })?.kind,
    ).toBe("thinking");

    const concurrentToolsMsg: UIMessage = {
      id: "a1",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "t1",
          toolName: "portfolio_overview",
          state: "input-available",
          input: {},
        },
        {
          type: "dynamic-tool",
          toolCallId: "t2",
          toolName: "period_performance",
          state: "input-streaming",
          input: {},
        },
      ],
    };
    const concurrentZh = resolveTurnPhase({
      streaming: true,
      steps: extractWorkSteps(concurrentToolsMsg, true, "zh"),
      awaitingApproval: false,
      hasFinalText: false,
      locale: "zh",
    });
    expect(concurrentZh?.label).toBe("读取账户记录等 2 项…");
    expect(concurrentZh?.announcement).toBe("读取账户记录…");

    const concurrentEn = resolveTurnPhase({
      streaming: true,
      steps: extractWorkSteps(concurrentToolsMsg, true, "en"),
      awaitingApproval: false,
      hasFinalText: false,
      locale: "en",
    });
    expect(concurrentEn?.label).toBe("Reading account records (+1)…");
    expect(concurrentEn?.announcement).toBe("Reading account records…");

    expect(
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(concurrentToolsMsg, true, "zh"),
        awaitingApproval: true,
        hasFinalText: false,
        locale: "zh",
      }),
    ).toEqual({
      kind: "awaiting_approval",
      key: "awaiting_approval",
      label: "等待确认",
      announcement: "等待确认",
    });

    const directTextMsg: UIMessage = {
      id: "a1",
      role: "assistant",
      parts: [{ type: "text", text: "{{cash-flows}} [inference]" }],
    };
    expect(
      resolveTurnPhase({
        streaming: true,
        steps: [],
        awaitingApproval: false,
        hasFinalText: hasFinalAnswerText(directTextMsg),
        locale: "en",
      }),
    ).toEqual({
      kind: "verifying",
      key: "verifying",
      label: "Verifying sources…",
      announcement: "Verifying sources…",
    });

    expect(
      resolveTurnPhase({
        streaming: false,
        steps: extractWorkSteps(step3TextStart, false, "zh"),
        awaitingApproval: false,
        hasFinalText: true,
        locale: "zh",
      }),
    ).toBeNull();
  });
});

type FakeRect = {
  top: number;
  bottom: number;
  left: number;
  right: number;
  width: number;
  height: number;
};

function installSyntheticDom() {
  type Listener = (event: unknown) => void;
  type FakeNode = {
    nodeType: number;
    nodeName: string;
    tagName: string;
    namespaceURI: string;
    ownerDocument: FakeDoc | null;
    childNodes: FakeNode[];
    parentNode: FakeNode | null;
    style: Record<string, string>;
    textContent: string | null;
    nodeValue?: string;
    data?: string;
    tabIndex: number;
    disabled: boolean;
    hidden: boolean;
    isConnected: boolean;
    scrollTop: number;
    scrollHeight: number;
    clientHeight: number;
    layoutTop: number;
    layoutHeight: number;
    layoutWidth: number;
    attributes: Map<string, string>;
    listeners: Map<string, Set<Listener>>;
    onChildMutation?: (node: FakeNode) => void;
    getAttribute: (name: string) => string | null;
    setAttribute: (name: string, value: string) => void;
    setAttributeNS: (_ns: string | null, name: string, value: string) => void;
    removeAttribute: (name: string) => void;
    addEventListener: (type: string, fn: Listener) => void;
    removeEventListener: (type: string, fn: Listener) => void;
    dispatchEvent: (event: {
      type: string;
      target?: unknown;
      currentTarget?: unknown;
      defaultPrevented?: boolean;
      preventDefault?: () => void;
      stopPropagation?: () => void;
    }) => boolean;
    appendChild: <T extends FakeNode>(child: T) => T;
    removeChild: <T extends FakeNode>(child: T) => T;
    insertBefore: <T extends FakeNode>(child: T, ref: FakeNode | null) => T;
    matches: (selector: string) => boolean;
    closest: (selector: string) => FakeNode | null;
    querySelectorAll: (selector: string) => FakeNode[];
    getClientRects: () => Array<{ width: number; height: number }>;
    getBoundingClientRect: () => FakeRect;
    focus: () => void;
  };
  type FakeDoc = {
    nodeType: number;
    defaultView: unknown;
    activeElement: FakeNode | null;
    documentElement: FakeNode;
    head: FakeNode;
    body: FakeNode;
    createElement: (tag: string) => FakeNode;
    createElementNS: (ns: string, tag: string) => FakeNode;
    createTextNode: (text: string) => FakeNode;
    createComment: (text: string) => FakeNode;
    getElementById: () => null;
    addEventListener: () => void;
    removeEventListener: () => void;
  };

  class FakeNodeBase {}
  class FakeElement extends FakeNodeBase {}
  class FakeHTMLElement extends FakeElement {}
  class FakeHTMLButtonElement extends FakeHTMLElement {}
  class FakeHTMLTextAreaElement extends FakeHTMLElement {}
  class FakeHTMLIFrameElement extends FakeHTMLElement {}

  const updateConnection = (node: FakeNode, connected: boolean) => {
    node.isConnected = connected;
    if (!connected && node.ownerDocument?.activeElement === node) {
      node.ownerDocument.activeElement = node.ownerDocument.body;
    }
    for (const child of node.childNodes) updateConnection(child, connected);
  };

  const readText = (node: FakeNode): string => {
    if (node.nodeType === 3) return node.nodeValue ?? "";
    return node.childNodes.map(readText).join("");
  };

  const notifyMutation = (node: FakeNode) => {
    let cur: FakeNode | null = node;
    while (cur) {
      cur.onChildMutation?.(cur);
      cur = cur.parentNode;
    }
  };

  const makeNode = (
    nodeType: number,
    nodeName: string,
    ownerDocument: FakeDoc | null,
    ns = "http://www.w3.org/1999/xhtml",
  ): FakeNode => {
    const attrs = new Map<string, string>();
    const listeners = new Map<string, Set<Listener>>();
    const base =
      nodeType === 1 && nodeName === "BUTTON"
        ? new FakeHTMLButtonElement()
        : nodeType === 1 && nodeName === "TEXTAREA"
          ? new FakeHTMLTextAreaElement()
          : nodeType === 1
            ? new FakeHTMLElement()
            : new FakeNodeBase();
    const node: FakeNode = Object.assign(base, {
      nodeType,
      nodeName,
      tagName: nodeName,
      namespaceURI: ns,
      ownerDocument,
      childNodes: [] as FakeNode[],
      parentNode: null as FakeNode | null,
      style: {} as Record<string, string>,
      textContent: null as string | null,
      tabIndex: nodeName === "BUTTON" || nodeName === "TEXTAREA" ? 0 : -1,
      disabled: false,
      hidden: false,
      isConnected: false,
      scrollTop: 0,
      scrollHeight: 0,
      clientHeight: 0,
      layoutTop: 0,
      layoutHeight: 24,
      layoutWidth: 120,
      attributes: attrs,
      listeners,
      getAttribute: (name: string) => attrs.get(name) ?? null,
      setAttribute: (name: string, value: string) => {
        attrs.set(name, String(value));
        if (name === "disabled") node.disabled = true;
        if (name === "hidden") node.hidden = true;
      },
      setAttributeNS: (_ns: string | null, name: string, value: string) => {
        attrs.set(name, String(value));
      },
      removeAttribute: (name: string) => {
        attrs.delete(name);
        if (name === "disabled") node.disabled = false;
        if (name === "hidden") node.hidden = false;
      },
      addEventListener: (type: string, fn: Listener) => {
        let set = listeners.get(type);
        if (!set) {
          set = new Set();
          listeners.set(type, set);
        }
        set.add(fn);
      },
      removeEventListener: (type: string, fn: Listener) => {
        listeners.get(type)?.delete(fn);
      },
      dispatchEvent: (event: {
        type: string;
        target?: unknown;
        currentTarget?: unknown;
        defaultPrevented?: boolean;
        preventDefault?: () => void;
        stopPropagation?: () => void;
      }) => {
        event.target ??= node;
        event.preventDefault ??= () => { event.defaultPrevented = true; };
        event.stopPropagation ??= () => {};
        let cur: FakeNode | null = node;
        while (cur) {
          event.currentTarget = cur;
          for (const fn of [...(cur.listeners.get(event.type) ?? [])]) fn(event);
          cur = cur.parentNode;
        }
        return !event.defaultPrevented;
      },
      appendChild<T extends FakeNode>(child: T): T {
        child.parentNode = node;
        node.childNodes.push(child);
        updateConnection(child, node.isConnected);
        notifyMutation(node);
        return child;
      },
      removeChild<T extends FakeNode>(child: T): T {
        node.childNodes = node.childNodes.filter(item => item !== child);
        child.parentNode = null;
        updateConnection(child, false);
        notifyMutation(node);
        return child;
      },
      insertBefore<T extends FakeNode>(child: T, ref: FakeNode | null): T {
        child.parentNode = node;
        const idx = ref ? node.childNodes.indexOf(ref) : -1;
        if (idx === -1) node.childNodes.push(child);
        else node.childNodes.splice(idx, 0, child);
        updateConnection(child, node.isConnected);
        notifyMutation(node);
        return child;
      },
      matches(selector: string) {
        if (selector === ":disabled") return node.disabled;
        const attrMatch = /^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/.exec(selector);
        if (attrMatch) {
          const [, name, value] = attrMatch;
          if (!attrs.has(name)) return false;
          return value === undefined ? true : attrs.get(name) === value;
        }
        return false;
      },
      closest(selector: string) {
        let cur: FakeNode | null = node;
        while (cur) {
          if (
            selector.includes("[hidden]") &&
            (cur.hidden || cur.attributes.has("hidden") || cur.attributes.get("aria-hidden") === "true")
          ) {
            return cur;
          }
          cur = cur.parentNode;
        }
        return null;
      },
      querySelectorAll(selector: string) {
        const found: FakeNode[] = [];
        const walk = (cur: FakeNode) => {
          for (const child of cur.childNodes) {
            if (child.nodeType === 1 && child.matches(selector)) found.push(child);
            walk(child);
          }
        };
        walk(node);
        return found;
      },
      getClientRects() {
        return node.hidden || !node.isConnected ? [] : [{ width: node.layoutWidth, height: node.layoutHeight }];
      },
      getBoundingClientRect(): FakeRect {
        let scrollOffset = 0;
        let cur = node.parentNode;
        while (cur) {
          scrollOffset += cur.scrollTop;
          cur = cur.parentNode;
        }
        const top = node.layoutTop - scrollOffset;
        return {
          top,
          bottom: top + node.layoutHeight,
          left: 0,
          right: node.layoutWidth,
          width: node.layoutWidth,
          height: node.layoutHeight,
        };
      },
      focus() {
        if (node.ownerDocument) {
          node.ownerDocument.activeElement = node;
        }
      },
    });

    Object.defineProperty(node, "textContent", {
      get() {
        return readText(node);
      },
      set(value: string | null) {
        node.childNodes = [];
        if (value) {
          const textNode = makeNode(3, "#text", ownerDocument);
          textNode.nodeValue = String(value);
          textNode.data = String(value);
          textNode.parentNode = node;
          node.childNodes.push(textNode);
        }
        notifyMutation(node);
      },
      configurable: true,
    });
    return node;
  };

  const doc: FakeDoc = {
    nodeType: 9,
    defaultView: null,
    activeElement: null,
    documentElement: null as unknown as FakeNode,
    head: null as unknown as FakeNode,
    body: null as unknown as FakeNode,
    createElement: (tag: string) => makeNode(1, tag.toUpperCase(), doc),
    createElementNS: (ns: string, tag: string) => makeNode(1, tag, doc, ns),
    createTextNode: (text: string) => {
      const textNode = makeNode(3, "#text", doc);
      textNode.nodeValue = text;
      textNode.data = text;
      return textNode;
    },
    createComment: (text: string) => {
      const commentNode = makeNode(8, "#comment", doc);
      commentNode.nodeValue = text;
      commentNode.data = text;
      return commentNode;
    },
    getElementById: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  doc.documentElement = makeNode(1, "HTML", doc);
  doc.documentElement.isConnected = true;
  doc.head = doc.documentElement.appendChild(makeNode(1, "HEAD", doc));
  doc.body = doc.documentElement.appendChild(makeNode(1, "BODY", doc));
  doc.activeElement = doc.body;
  const fakeWindow = {
    document: doc,
    innerHeight: 600,
    HTMLElement: FakeHTMLElement,
    HTMLButtonElement: FakeHTMLButtonElement,
    HTMLTextAreaElement: FakeHTMLTextAreaElement,
    HTMLIFrameElement: FakeHTMLIFrameElement,
    getComputedStyle: () => ({ visibility: "visible" }),
  };
  doc.defaultView = fakeWindow;

  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("window", fakeWindow);
  vi.stubGlobal("document", doc);
  vi.stubGlobal("HTMLElement", FakeHTMLElement);
  vi.stubGlobal("HTMLButtonElement", FakeHTMLButtonElement);
  vi.stubGlobal("HTMLTextAreaElement", FakeHTMLTextAreaElement);
  vi.stubGlobal("HTMLIFrameElement", FakeHTMLIFrameElement);
  vi.stubGlobal("Element", FakeElement);
  vi.stubGlobal("Node", FakeNodeBase);
  vi.stubGlobal("getComputedStyle", () => ({ visibility: "visible" }));

  return { doc, fakeWindow, makeNode };
}

describe("live region phase announcer", () => {
  it("commits strictly once per phase key to the real role=status live region across tokens, concurrency changes, same-tool switches, and stop", async () => {
    const { doc } = installSyntheticDom();

    for (const locale of ["zh", "en"] as const) {
      const t = locale === "zh" ? zh : en;
      const host = doc.body.appendChild(doc.createElement("div"));
      const root = createRoot(host as unknown as Element);

      await act(async () => {
        root.render(el(AssistantStatusAnnouncer, { signal: null }));
      });

      const liveRegion = host.querySelectorAll('[role="status"]')[0];
      expect(liveRegion).toBeDefined();
      expect(liveRegion.getAttribute("aria-atomic")).toBe("true");

      const commits: string[] = [];
      let lastCommittedChild: unknown = null;
      const recordIfCommitted = () => {
        const child = liveRegion.childNodes[0] ?? null;
        if (child && child !== lastCommittedChild) {
          lastCommittedChild = child;
          commits.push(liveRegion.textContent ?? "");
        }
      };
      liveRegion.onChildMutation = recordIfCommitted;

      const pushSignal = async (signal: AnnouncementSignal | null) => {
        await act(async () => {
          root.render(el(AssistantStatusAnnouncer, { signal }));
        });
      };

      const pushPhase = async (attemptId: number, message: UIMessage | null) => {
        const phase = resolveTurnPhase({
          streaming: true,
          steps: extractWorkSteps(message, true, locale),
          awaitingApproval: false,
          hasFinalText: hasFinalAnswerText(message),
          locale,
        });
        await pushSignal(phaseAnnouncementSignal(attemptId, phase));
      };

      await pushPhase(1, null);
      for (let i = 0; i < 25; i++) {
        await pushPhase(1, {
          id: "a1",
          role: "assistant",
          parts: [{ type: "reasoning", text: "r".repeat(i + 1) }],
        });
      }

      for (let i = 0; i < 15; i++) {
        await pushPhase(1, {
          id: "a1",
          role: "assistant",
          parts: [
            { type: "step-start" },
            {
              type: "dynamic-tool",
              toolCallId: "t1",
              toolName: "portfolio_overview",
              state: i < 8 ? "input-streaming" : "input-available",
              input: { partial: i },
            },
          ],
        });
      }

      await pushPhase(1, {
        id: "a1",
        role: "assistant",
        parts: [
          { type: "step-start" },
          {
            type: "dynamic-tool",
            toolCallId: "t1",
            toolName: "portfolio_overview",
            state: "input-available",
            input: {},
          },
          {
            type: "dynamic-tool",
            toolCallId: "t2",
            toolName: "period_performance",
            state: "input-available",
            input: {},
          },
        ],
      });

      await pushPhase(1, {
        id: "a1",
        role: "assistant",
        parts: [
          { type: "step-start" },
          {
            type: "dynamic-tool",
            toolCallId: "t1",
            toolName: "portfolio_overview",
            state: "input-available",
            input: {},
          },
          {
            type: "dynamic-tool",
            toolCallId: "t2",
            toolName: "period_performance",
            state: "output-available",
            input: {},
            output: { status: "ok", evidence_id: "ev_2" },
          },
        ],
      });

      await pushPhase(1, {
        id: "a1",
        role: "assistant",
        parts: [
          { type: "step-start" },
          {
            type: "dynamic-tool",
            toolCallId: "t1",
            toolName: "portfolio_overview",
            state: "output-error",
            input: {},
            errorText: "transient",
          },
        ],
      });

      await pushPhase(1, {
        id: "a1",
        role: "assistant",
        parts: [
          { type: "step-start" },
          {
            type: "dynamic-tool",
            toolCallId: "t1",
            toolName: "portfolio_overview",
            state: "output-error",
            input: {},
            errorText: "transient",
          },
          { type: "step-start" },
          {
            type: "dynamic-tool",
            toolCallId: "t3",
            toolName: "portfolio_overview",
            state: "input-available",
            input: {},
          },
        ],
      });

      let refText = "";
      for (let i = 0; i < 30; i++) {
        refText += "x";
        await pushPhase(1, {
          id: "a1",
          role: "assistant",
          parts: [
            { type: "step-start" },
            {
              type: "dynamic-tool",
              toolCallId: "t3",
              toolName: "portfolio_overview",
              state: "output-available",
              input: {},
              output: { status: "ok", evidence_id: "ev_1" },
            },
            { type: "step-start" },
            { type: "text", text: refText },
          ],
        });
      }

      await pushSignal({
        attemptId: 1,
        phaseKey: "terminal:completed",
        text: turnAnnouncementText({ kind: "completed" }, t),
      });

      expect(commits).toEqual(
        locale === "zh"
          ? ["思考中…", "读取账户记录…", "读取账户记录…", "核对来源…", "回复已就绪。"]
          : [
              "Thinking…",
              "Reading account records…",
              "Reading account records…",
              "Verifying sources…",
              "Response ready.",
            ],
      );
      expect(commits).toHaveLength(5);

      await pushPhase(2, null);
      await pushSignal({
        attemptId: 2,
        phaseKey: "terminal:stopped",
        text: turnAnnouncementText({ kind: "stopped" }, t),
      });
      expect(commits.slice(5)).toEqual(
        locale === "zh" ? ["思考中…", "已停止生成。"] : ["Thinking…", "Generation stopped."],
      );

      await act(async () => {
        root.unmount();
      });
      doc.body.removeChild(host);
    }
  });
});

describe("retry focus handoff and reading anchor", () => {
  it("moves focus to the new live status row when Retry disappears and hands off to the composer on completion", async () => {
    const { doc } = installSyntheticDom();
    const container = doc.body.appendChild(doc.createElement("div"));

    let retryRef: HTMLElement | null = null;
    let statusRef: HTMLElement | null = null;
    let composerRef: HTMLElement | null = null;
    let otherButtonRef: HTMLElement | null = null;
    let triggerRetry!: () => void;
    let triggerComplete!: () => void;

    function Harness({ renderStatus }: { renderStatus: boolean }) {
      const [mode, setMode] = useState<"interrupted" | "streaming" | "completed">("interrupted");
      const pendingRetryFocus = useRef(false);
      const statusWasFocused = useRef(false);
      const statusEl = useRef<HTMLElement | null>(null);
      const composerEl = useRef<HTMLElement | null>(null);

      triggerRetry = () => {
        pendingRetryFocus.current = true;
        setMode("streaming");
      };
      triggerComplete = () => setMode("completed");

      useLayoutEffect(() => {
        if (pendingRetryFocus.current) {
          pendingRetryFocus.current = false;
          handoffRetryFocus(statusEl.current, composerEl.current);
          statusWasFocused.current = doc.activeElement === (statusEl.current as unknown);
          return;
        }
        if (mode !== "streaming" && statusWasFocused.current) {
          statusWasFocused.current = false;
          handoffCompletedStatusFocus(true, composerEl.current);
        }
      }, [mode]);

      return el(
        "div",
        null,
        el("button", {
          type: "button",
          ref: (node: HTMLElement | null) => { otherButtonRef = node; },
        }, "Close"),
        mode === "interrupted" &&
          el("button", {
            type: "button",
            ref: (node: HTMLElement | null) => { retryRef = node; },
            onClick: triggerRetry,
          }, "重试"),
        mode === "streaming" &&
          renderStatus &&
          el("div", {
            tabIndex: -1,
            "data-assistant-status": "",
            ref: (node: HTMLElement | null) => {
              statusEl.current = node;
              statusRef = node;
            },
          }, "思考中…"),
        mode === "completed" && el("p", null, "本期净盈亏 £21.50"),
        el("textarea", {
          ref: (node: HTMLElement | null) => {
            composerEl.current = node;
            composerRef = node;
          },
        }),
      );
    }

    const root = createRoot(container as unknown as Element);
    await act(async () => {
      root.render(el(Harness, { renderStatus: true }));
    });

    retryRef!.focus();
    expect(doc.activeElement).toBe(retryRef);

    await act(async () => {
      triggerRetry();
    });
    expect(doc.activeElement).toBe(statusRef);
    expect(doc.activeElement).not.toBe(doc.body);

    await act(async () => {
      triggerComplete();
    });
    expect(doc.activeElement).toBe(composerRef);
    expect(doc.activeElement).not.toBe(doc.body);

    await act(async () => {
      root.unmount();
    });

    const fallbackContainer = doc.body.appendChild(doc.createElement("div"));
    const fallbackRoot = createRoot(fallbackContainer as unknown as Element);
    await act(async () => {
      fallbackRoot.render(el(Harness, { renderStatus: false }));
    });
    retryRef!.focus();
    await act(async () => {
      triggerRetry();
    });
    expect(doc.activeElement).toBe(composerRef);

    otherButtonRef!.focus();
    expect(handoffCompletedStatusFocus(true, composerRef)).toBe(false);
    expect(doc.activeElement).toBe(otherButtonRef);

    await act(async () => {
      fallbackRoot.unmount();
    });
  });

  it("scrolls an appended older-turn retry status into the transcript viewport before focusing, or falls back to the visible composer", () => {
    const { doc } = installSyntheticDom();
    const scroller = doc.body.appendChild(doc.createElement("div"));
    scroller.layoutTop = 60;
    scroller.layoutHeight = 240;
    scroller.scrollTop = 0;

    const appendedStatus = scroller.appendChild(doc.createElement("div"));
    appendedStatus.tabIndex = -1;
    appendedStatus.layoutTop = 680;
    appendedStatus.layoutHeight = 24;

    const composer = doc.body.appendChild(doc.createElement("textarea"));
    composer.layoutTop = 320;
    composer.layoutHeight = 40;

    expect(
      isControlVisibleInContainer(
        appendedStatus as unknown as HTMLElement,
        scroller as unknown as HTMLElement,
      ),
    ).toBe(false);

    handoffRetryFocus(
      appendedStatus as unknown as HTMLElement,
      composer as unknown as HTMLElement,
      scroller as unknown as HTMLElement,
    );

    expect(scroller.scrollTop).toBeGreaterThan(0);
    expect(
      isControlVisibleInContainer(
        appendedStatus as unknown as HTMLElement,
        scroller as unknown as HTMLElement,
      ),
    ).toBe(true);
    expect(doc.activeElement).toBe(appendedStatus);

    const clippedStatus = doc.body.appendChild(doc.createElement("div"));
    clippedStatus.tabIndex = -1;
    clippedStatus.layoutTop = 900;
    clippedStatus.layoutHeight = 24;

    handoffRetryFocus(
      clippedStatus as unknown as HTMLElement,
      composer as unknown as HTMLElement,
      scroller as unknown as HTMLElement,
    );
    expect(doc.activeElement).toBe(composer);
  });

  it("compensates scrollTop before paint when a turn above the reading anchor grows on settlement", () => {
    const { doc } = installSyntheticDom();
    const viewport = doc.body.appendChild(doc.createElement("div"));
    viewport.layoutTop = 60;
    viewport.layoutHeight = 300;
    viewport.scrollTop = 250;

    const turn1 = viewport.appendChild(doc.createElement("li"));
    turn1.setAttribute("data-exchange-id", "u1");
    turn1.layoutTop = 60;
    turn1.layoutHeight = 200;

    const turn2 = viewport.appendChild(doc.createElement("li"));
    turn2.setAttribute("data-exchange-id", "u2");
    turn2.layoutTop = 320;
    turn2.layoutHeight = 200;

    const beforeTop = turn2.getBoundingClientRect().top;
    const anchor = captureReadingAnchor(viewport as unknown as HTMLElement, "u1");
    expect(anchor?.node).toBe(turn2);

    turn1.layoutHeight = 380;
    turn2.layoutTop = 500;

    const delta = restoreReadingAnchor(viewport as unknown as HTMLElement, anchor);
    expect(delta).toBe(180);
    expect(viewport.scrollTop).toBe(430);
    expect(turn2.getBoundingClientRect().top).toBe(beforeTop);
  });
});
