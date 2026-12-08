import type { UIMessage } from "ai";
import { act, createElement as el, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handoffCompletedStatusFocus, handoffRetryFocus } from "./focus";
import {
  hasAssistantTextPart,
  nextPhaseAnnouncement,
  resolveTurnPhase,
  type AnnouncedPhaseState,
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
  it("progresses from thinking to running tools to verifying sources in Chinese and English", () => {
    const thinkingZh = resolveTurnPhase({
      streaming: true,
      steps: [],
      awaitingApproval: false,
      hasTextPart: false,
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
      hasTextPart: false,
      locale: "en",
    });
    expect(thinkingEn).toEqual({
      kind: "thinking",
      key: "thinking",
      label: "Thinking…",
      announcement: "Thinking…",
    });

    const singleToolMsg: UIMessage = {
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
      ],
    };
    const singleToolZh = resolveTurnPhase({
      streaming: true,
      steps: extractWorkSteps(singleToolMsg, true, "zh"),
      awaitingApproval: false,
      hasTextPart: hasAssistantTextPart(singleToolMsg),
      locale: "zh",
    });
    expect(singleToolZh).toEqual({
      kind: "tool",
      key: "tool:t1",
      label: "读取账户记录…",
      announcement: "读取账户记录…",
    });

    const singleToolEn = resolveTurnPhase({
      streaming: true,
      steps: extractWorkSteps(singleToolMsg, true, "en"),
      awaitingApproval: false,
      hasTextPart: hasAssistantTextPart(singleToolMsg),
      locale: "en",
    });
    expect(singleToolEn).toEqual({
      kind: "tool",
      key: "tool:t1",
      label: "Reading account records…",
      announcement: "Reading account records…",
    });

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
    expect(
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(concurrentToolsMsg, true, "zh"),
        awaitingApproval: false,
        hasTextPart: false,
        locale: "zh",
      })?.label,
    ).toBe("读取账户记录等 2 项…");
    expect(
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(concurrentToolsMsg, true, "en"),
        awaitingApproval: false,
        hasTextPart: false,
        locale: "en",
      })?.label,
    ).toBe("Reading account records (+1)…");

    const approvalPhase = resolveTurnPhase({
      streaming: true,
      steps: extractWorkSteps(singleToolMsg, true, "zh"),
      awaitingApproval: true,
      hasTextPart: false,
      locale: "zh",
    });
    expect(approvalPhase?.kind).toBe("awaiting_approval");
    expect(approvalPhase?.label).toBe("等待确认");

    const finishedToolsMsg: UIMessage = {
      id: "a1",
      role: "assistant",
      parts: [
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
    expect(
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(finishedToolsMsg, true, "zh"),
        awaitingApproval: false,
        hasTextPart: false,
        locale: "zh",
      }),
    ).toEqual({
      kind: "verifying",
      key: "verifying",
      label: "核对来源…",
      announcement: "核对来源…",
    });
    expect(
      resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(finishedToolsMsg, true, "en"),
        awaitingApproval: false,
        hasTextPart: false,
        locale: "en",
      }),
    ).toEqual({
      kind: "verifying",
      key: "verifying",
      label: "Verifying sources…",
      announcement: "Verifying sources…",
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
        hasTextPart: hasAssistantTextPart(directTextMsg),
        locale: "zh",
      })?.kind,
    ).toBe("verifying");

    expect(
      resolveTurnPhase({
        streaming: false,
        steps: extractWorkSteps(finishedToolsMsg, false, "zh"),
        awaitingApproval: false,
        hasTextPart: true,
        locale: "zh",
      }),
    ).toBeNull();
  });
});

describe("screen reader phase announcement count", () => {
  it("announces strictly once per phase transition and never per streamed token", () => {
    for (const locale of ["zh", "en"] as const) {
      const t = locale === "zh" ? zh : en;
      const spoken: string[] = [];
      let state: AnnouncedPhaseState = null;

      const emit = (message: UIMessage | null) => {
        const phase = resolveTurnPhase({
          streaming: true,
          steps: extractWorkSteps(message, true, locale),
          awaitingApproval: false,
          hasTextPart: hasAssistantTextPart(message),
          locale,
        });
        const next = nextPhaseAnnouncement(state, 1, phase);
        state = next.state;
        if (next.announcement) spoken.push(next.announcement);
      };

      emit(null);
      for (let i = 0; i < 25; i++) {
        emit({
          id: "a1",
          role: "assistant",
          parts: [{ type: "reasoning", text: "r".repeat(i + 1) }],
        });
      }

      for (let i = 0; i < 20; i++) {
        emit({
          id: "a1",
          role: "assistant",
          parts: [
            {
              type: "dynamic-tool",
              toolCallId: "t1",
              toolName: "portfolio_overview",
              state: i < 10 ? "input-streaming" : "input-available",
              input: { partial: i },
            },
          ],
        });
      }

      let refText = "";
      for (let i = 0; i < 40; i++) {
        refText += "x";
        emit({
          id: "a1",
          role: "assistant",
          parts: [
            {
              type: "dynamic-tool",
              toolCallId: "t1",
              toolName: "portfolio_overview",
              state: "output-available",
              input: {},
              output: { status: "ok", evidence_id: "ev_1" },
            },
            { type: "text", text: refText },
          ],
        });
      }

      spoken.push(turnAnnouncementText({ kind: "completed" }, t));

      expect(spoken).toEqual(
        locale === "zh"
          ? ["思考中…", "读取账户记录…", "核对来源…", "回复已就绪。"]
          : ["Thinking…", "Reading account records…", "Verifying sources…", "Response ready."],
      );
      expect(spoken).toHaveLength(4);
    }
  });

  it("announces each distinct tool step once and emits a single stopped announcement on cancel", () => {
    const spoken: string[] = [];
    let state: AnnouncedPhaseState = null;

    const pushPhase = (message: UIMessage | null) => {
      const phase = resolveTurnPhase({
        streaming: true,
        steps: extractWorkSteps(message, true, "zh"),
        awaitingApproval: false,
        hasTextPart: hasAssistantTextPart(message),
        locale: "zh",
      });
      const next = nextPhaseAnnouncement(state, 2, phase);
      state = next.state;
      if (next.announcement) spoken.push(next.announcement);
    };

    pushPhase(null);
    pushPhase({
      id: "a2",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "s1",
          toolName: "portfolio_overview",
          state: "input-available",
          input: {},
        },
      ],
    });
    pushPhase({
      id: "a2",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolCallId: "s1",
          toolName: "portfolio_overview",
          state: "output-available",
          input: {},
          output: { status: "ok", evidence_id: "ev_1" },
        },
        {
          type: "dynamic-tool",
          toolCallId: "s2",
          toolName: "period_performance",
          state: "input-available",
          input: {},
        },
      ],
    });
    spoken.push(turnAnnouncementText({ kind: "stopped" }, zh));

    expect(spoken).toEqual(["思考中…", "读取账户记录…", "核对区间收益…", "已停止生成。"]);
  });
});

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
    attributes: Map<string, string>;
    listeners: Map<string, Set<Listener>>;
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
    getClientRects: () => Array<{ width: number; height: number }>;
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
        return child;
      },
      removeChild<T extends FakeNode>(child: T): T {
        node.childNodes = node.childNodes.filter(item => item !== child);
        child.parentNode = null;
        updateConnection(child, false);
        return child;
      },
      insertBefore<T extends FakeNode>(child: T, ref: FakeNode | null): T {
        child.parentNode = node;
        const idx = ref ? node.childNodes.indexOf(ref) : -1;
        if (idx === -1) node.childNodes.push(child);
        else node.childNodes.splice(idx, 0, child);
        updateConnection(child, node.isConnected);
        return child;
      },
      matches(selector: string) {
        if (selector === ":disabled") return node.disabled;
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
      getClientRects() {
        return node.hidden || !node.isConnected ? [] : [{ width: 120, height: 24 }];
      },
      focus() {
        if (node.ownerDocument) {
          node.ownerDocument.activeElement = node;
        }
      },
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

  return { doc, makeNode };
}

describe("retry focus handoff", () => {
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
});
