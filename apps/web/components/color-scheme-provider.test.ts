import { act, createElement as el, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  COLOR_SCHEME_ATTRIBUTE,
  COLOR_SCHEME_STORAGE_KEY,
  DEFAULT_COLOR_SCHEME,
  THEME_COLOR_BY_SCHEME,
  colorSchemeHtmlProps,
  colorSchemeInitScript,
  isColorScheme,
} from "@/lib/color-scheme";
import {
  ColorSchemeProvider,
  resetColorSchemeStoreForTests,
  resolveColorScheme,
  useColorScheme,
  useComputedColorScheme,
} from "./color-scheme-provider";
import { ColorSchemeScript } from "./color-scheme-script";
import { LocaleProvider } from "./locale-provider";
import { WorkspaceShell } from "@/workspace/shell";

vi.mock("next/navigation", () => ({
  usePathname: () => window.location.pathname,
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({}),
}));
vi.mock("@tanstack/react-query", async (original) => ({
  ...await original<typeof import("@tanstack/react-query")>(),
  useQuery: () => ({}),
}));
vi.mock("@/workspace/assistant/context", () => ({ useAssistant: () => ({ visible: false }) }));
vi.mock("@/workspace/assistant/shell", () => ({}));
vi.mock("@/workspace/command-palette", () => ({ CommandPalette: () => null }));
vi.mock("@/workspace/link", () => ({ default: "a" }));
vi.mock("@/components/ui/button", () => ({ Button: () => null, buttonVariants: () => "" }));
vi.mock("@/components/ui/dropdown-menu", async (original) => ({
  ...await original<typeof import("@/components/ui/dropdown-menu")>(),
  DropdownMenu: () => null,
}));
vi.mock("@/workspace/foundation", async (original) => ({
  ...await original<typeof import("@/workspace/foundation")>(),
  Tip: ({ children }: { children: React.ReactNode }) => children,
}));

function createFakeBrowser({
  stored = null as string | null,
  prefersDark = false,
  pathname = "/",
  throwOnStorageAccess = false,
} = {}) {
  const storage = new Map<string, string>();
  if (stored !== null) storage.set(COLOR_SCHEME_STORAGE_KEY, stored);
  const attrs = new Map<string, string>();
  const metaContents = new Map<string, string>([
    ["color-scheme", "light dark"],
    ["theme-color", THEME_COLOR_BY_SCHEME.dark],
  ]);
  const mqlListeners = new Set<() => void>();
  const windowListeners = new Map<string, Set<(event: unknown) => void>>();
  let dark = prefersDark;
  let throwOnGetItem = false;

  const localStorage = {
    getItem: (key: string) => {
      if (throwOnGetItem) throw new Error("SecurityError: getItem blocked");
      return storage.get(key) ?? null;
    },
    setItem: (key: string, value: string) => {
      storage.set(key, value);
    },
    removeItem: (key: string) => {
      storage.delete(key);
    },
  };

  const matchMedia = (query: string) => ({
    get matches() {
      return query === "(prefers-color-scheme: dark)" && dark;
    },
    addEventListener: (_type: string, listener: () => void) => {
      mqlListeners.add(listener);
    },
    removeEventListener: (_type: string, listener: () => void) => {
      mqlListeners.delete(listener);
    },
  });

  type FakeDomNode = {
    nodeType: number;
    nodeName: string;
    tagName: string;
    ownerDocument: unknown;
    childNodes: FakeDomNode[];
    parentNode: FakeDomNode | null;
    style: Record<string, string>;
    dataset: Record<string, string>;
    querySelector: () => null;
    toggleAttribute: () => void;
    textContent: string | null;
    getAttribute: (name: string) => string | null;
    setAttribute: (name: string, value: string) => void;
    removeAttribute: (name: string) => void;
    addEventListener: () => void;
    removeEventListener: () => void;
    appendChild: (child: FakeDomNode) => FakeDomNode;
    removeChild: (child: FakeDomNode) => FakeDomNode;
    insertBefore: (child: FakeDomNode, ref: FakeDomNode | null) => FakeDomNode;
  };

  const makeDomNode = (nodeType: number, nodeName: string): FakeDomNode => {
    const attributes = nodeName === "HTML" ? attrs : new Map<string, string>();
    const node: FakeDomNode = {
      nodeType,
      nodeName,
      tagName: nodeName,
      ownerDocument: null,
      childNodes: [],
      parentNode: null,
      style: {},
      dataset: {},
      querySelector: () => null,
      toggleAttribute: () => {},
      textContent: null,
      getAttribute: (name) => attributes.get(name) ?? null,
      setAttribute: (name, value) => attributes.set(name, value),
      removeAttribute: (name) => attributes.delete(name),
      addEventListener: () => {},
      removeEventListener: () => {},
      appendChild: (child) => {
        child.parentNode = node;
        node.childNodes.push(child);
        return child;
      },
      removeChild: (child) => {
        node.childNodes = node.childNodes.filter((item) => item !== child);
        child.parentNode = null;
        return child;
      },
      insertBefore: (child, ref) => {
        child.parentNode = node;
        const idx = ref ? node.childNodes.indexOf(ref) : -1;
        if (idx === -1) node.childNodes.push(child);
        else node.childNodes.splice(idx, 0, child);
        return child;
      },
    };
    return node;
  };

  const makeMetaNode = (metaName: string) => ({
    getAttribute: (attr: string) => (attr === "content" ? (metaContents.get(metaName) ?? null) : null),
    setAttribute: (attr: string, value: string) => {
      if (attr === "content") metaContents.set(metaName, value);
    },
  });

  const metaNodes: Record<string, ReturnType<typeof makeMetaNode>> = {
    'meta[name="color-scheme"]': makeMetaNode("color-scheme"),
    'meta[name="theme-color"]': makeMetaNode("theme-color"),
  };

  const documentElement = makeDomNode(1, "HTML");
  const head = makeDomNode(1, "HEAD");
  const body = makeDomNode(1, "BODY");

  const fakeWindow: Record<string, unknown> = {
    location: { pathname },
    navigator: { userAgent: "test" },
    matchMedia,
    HTMLIFrameElement: function HTMLIFrameElement() {},
    setTimeout: vi.fn(() => 1),
    clearTimeout: vi.fn(),
    addEventListener: (type: string, listener: (event: unknown) => void) => {
      let set = windowListeners.get(type);
      if (!set) {
        set = new Set();
        windowListeners.set(type, set);
      }
      set.add(listener);
    },
    removeEventListener: (type: string, listener: (event: unknown) => void) => {
      windowListeners.get(type)?.delete(listener);
    },
  };

  if (throwOnStorageAccess) {
    Object.defineProperty(fakeWindow, "localStorage", {
      get() {
        throw new Error("SecurityError: storage blocked");
      },
      configurable: true,
    });
  } else {
    fakeWindow.localStorage = localStorage;
  }

  const fakeDocument = {
    nodeType: 9,
    defaultView: fakeWindow,
    documentElement,
    head,
    body,
    getElementById: () => null,
    createElementNS: (_ns: string, tag: string) => fakeDocument.createElement(tag),
    querySelector: (selector: string) => metaNodes[selector] ?? null,
    querySelectorAll: () => [],
    addEventListener: () => {},
    removeEventListener: () => {},
    createElement: (tag: string) => {
      const node = makeDomNode(1, tag.toUpperCase());
      node.ownerDocument = fakeDocument;
      return node;
    },
    createTextNode: (text: string) => ({
      ...makeDomNode(3, "#text"),
      ownerDocument: fakeDocument,
      nodeValue: text,
      data: text,
    }),
    createComment: (text: string) => ({
      ...makeDomNode(8, "#comment"),
      ownerDocument: fakeDocument,
      nodeValue: text,
      data: text,
    }),
  };
  documentElement.ownerDocument = fakeDocument;
  head.ownerDocument = fakeDocument;
  body.ownerDocument = fakeDocument;
  fakeWindow.document = fakeDocument;

  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("window", fakeWindow);
  vi.stubGlobal("document", fakeDocument);

  return {
    storage,
    attrs,
    metaContents,
    fakeDocument,
    setPrefersDark(next: boolean) {
      dark = next;
      for (const listener of mqlListeners) listener();
    },
    setThrowOnGetItem(next: boolean) {
      throwOnGetItem = next;
    },
    dispatchStorage(newValue: string | null) {
      if (newValue === null) storage.delete(COLOR_SCHEME_STORAGE_KEY);
      else storage.set(COLOR_SCHEME_STORAGE_KEY, newValue);
      for (const listener of windowListeners.get("storage") ?? []) {
        listener({
          storageArea: localStorage,
          key: COLOR_SCHEME_STORAGE_KEY,
          newValue,
        });
      }
    },
    dispatchQueuedStorage(
      newValue: string | null,
      key: string | null = COLOR_SCHEME_STORAGE_KEY,
    ) {
      for (const listener of windowListeners.get("storage") ?? []) {
        listener({
          storageArea: localStorage,
          key,
          newValue,
        });
      }
    },
  };
}

afterEach(() => {
  resetColorSchemeStoreForTests();
  vi.unstubAllGlobals();
});

describe("color-scheme script and provider", () => {
  it("defaults to dark, validates colour scheme values, and emits matching html props", () => {
    expect(DEFAULT_COLOR_SCHEME).toBe("dark");
    expect(isColorScheme("light")).toBe(true);
    expect(isColorScheme("dark")).toBe(true);
    expect(isColorScheme("auto")).toBe(true);
    expect(isColorScheme("sepia")).toBe(false);
    expect(colorSchemeHtmlProps).toEqual({
      suppressHydrationWarning: true,
      [COLOR_SCHEME_ATTRIBUTE]: "dark",
    });
  });

  it("renders a blocking head script that defaults fresh visitors to dark and honours stored light, dark, and auto", () => {
    const html = renderToStaticMarkup(el(ColorSchemeScript, {}));
    expect(html).toContain("<script");
    expect(html).toContain(COLOR_SCHEME_STORAGE_KEY);
    expect(html).toContain(COLOR_SCHEME_ATTRIBUTE);

    const script = colorSchemeInitScript();

    const freshLightOs = createFakeBrowser({ stored: null, prefersDark: false });
    new Function(script)();
    expect(freshLightOs.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");
    expect(freshLightOs.metaContents.get("color-scheme")).toBe("dark");
    expect(freshLightOs.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.dark);

    const light = createFakeBrowser({ stored: "light", prefersDark: true });
    new Function(script)();
    expect(light.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("light");
    expect(light.metaContents.get("color-scheme")).toBe("light");
    expect(light.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.light);

    const dark = createFakeBrowser({ stored: "dark", prefersDark: false });
    new Function(script)();
    expect(dark.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");
    expect(dark.metaContents.get("color-scheme")).toBe("dark");
    expect(dark.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.dark);

    const autoDark = createFakeBrowser({ stored: "auto", prefersDark: true });
    new Function(script)();
    expect(autoDark.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");
    expect(autoDark.metaContents.get("color-scheme")).toBe("dark");
    expect(autoDark.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.dark);

    const autoLight = createFakeBrowser({ stored: "auto", prefersDark: false });
    new Function(script)();
    expect(autoLight.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("light");
    expect(autoLight.metaContents.get("color-scheme")).toBe("light");
    expect(autoLight.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.light);
  });

  it("returns SSR-safe dark snapshots by default", () => {
    function Probe() {
      const { colorScheme, resolvedColorScheme, osColorScheme } = useColorScheme();
      const computed = useComputedColorScheme();
      return el("span", null, `${colorScheme}:${resolvedColorScheme}:${computed}:${String(osColorScheme)}`);
    }
    const html = renderToStaticMarkup(el(ColorSchemeProvider, null, el(Probe)));
    expect(html).toBe("<span>dark:dark:dark:null</span>");
  });

  it("follows OS and cross-tab appearance changes on the web", () => {
    expect(resolveColorScheme("auto", "dark")).toBe("dark");
    expect(resolveColorScheme("light", "dark")).toBe("light");
    expect(resolveColorScheme("dark", "light")).toBe("dark");

    const env = createFakeBrowser({ stored: "auto", prefersDark: false });
    const root = createRoot(env.fakeDocument.createElement("div") as unknown as Element);
    act(() => root.render(el(ColorSchemeProvider, { children: null })));
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("light");
    expect(env.metaContents.get("color-scheme")).toBe("light");
    expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.light);

    act(() => env.setPrefersDark(true));
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");
    expect(env.metaContents.get("color-scheme")).toBe("dark");
    expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.dark);

    act(() => env.dispatchStorage("light"));
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("light");
    expect(env.metaContents.get("color-scheme")).toBe("light");
    expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.light);
    act(() => root.unmount());
  });

  it("keeps the scheme, metadata, localized title and navigation in sync across page changes", () => {
    const env = createFakeBrowser({ stored: "auto" });
    const container = env.fakeDocument.createElement("div");
    const root = createRoot(container as unknown as Element);
    let onHeadChange: () => void;
    vi.stubGlobal("MutationObserver", class {
      constructor(callback: () => void) { onHeadChange = callback; }
      observe() {}
      disconnect() {}
    });
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    vi.stubGlobal("cancelAnimationFrame", vi.fn());
    Object.assign(env.fakeDocument.documentElement.style, { setProperty: vi.fn(), removeProperty: vi.fn() });
    new Function(colorSchemeInitScript())();

    function selected(node: typeof container): Array<string | null> {
      return node.getAttribute("aria-current") === "page" ? [node.getAttribute("href")] : node.childNodes.flatMap(selected);
    }
    function renderPage(path: string, label: string) {
      window.location.pathname = path;
      const page = el(WorkspaceShell, { children: el("h1", { key: path }, label) });
      act(() => root.render(el(ColorSchemeProvider, { children: el(LocaleProvider, { children: page }) })));
    }
    function visit(path: string, label: string, scheme: "light" | "dark") {
      renderPage(path, label);
      expect(document.title).toBe(label + " · Trading Max");
      expect(selected(container)).toEqual([path, path]);
      document.title = "Trading Max";
      onHeadChange();
      expect(document.title).toBe(label + " · Trading Max");
      expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe(scheme);
      expect(env.metaContents.get("color-scheme")).toBe(scheme);
      expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME[scheme]);
    }
    visit("/", "组合总览", "light");
    visit("/holdings", "持仓与穿透", "light");
    renderPage("/holdings-old", "页面不存在");
    expect(selected(container)).toEqual([]);
    act(() => env.setPrefersDark(true));
    visit("/", "组合总览", "dark");
    visit("/analytics", "收益与风险", "dark");
    act(() => env.dispatchStorage("light"));
    visit("/", "组合总览", "light");
    act(() => root.unmount());
  });

  it("falls back to dark in both init script and provider when localStorage getter throws", () => {
    const script = colorSchemeInitScript();
    const env = createFakeBrowser({ prefersDark: false, throwOnStorageAccess: true });

    new Function(script)();
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");
    expect(env.metaContents.get("color-scheme")).toBe("dark");
    expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.dark);

    let latest = "";
    function Probe() {
      const { colorScheme, resolvedColorScheme, osColorScheme } = useColorScheme();
      const computed = useComputedColorScheme();
      useEffect(() => {
        latest = `${colorScheme}:${resolvedColorScheme}:${computed}:${osColorScheme}`;
      });
      return el("span", null, `${colorScheme}:${resolvedColorScheme}:${computed}`);
    }

    const container = env.fakeDocument.createElement("div");
    const root = createRoot(container as unknown as Element);

    act(() => {
      root.render(el(ColorSchemeProvider, { children: el(Probe) }));
    });

    expect(latest).toBe("dark:dark:dark:light");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");
    expect(env.metaContents.get("color-scheme")).toBe("dark");
    expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.dark);

    act(() => {
      root.unmount();
    });
  });

  it("applies the current stored value instead of a stale queued storage event newValue and ignores other keys", () => {
    const env = createFakeBrowser({ stored: "dark", prefersDark: false });

    let latestState = "";
    let latestSet: ((value: "light" | "dark" | "auto") => void) | null = null;
    function Probe() {
      const { colorScheme, resolvedColorScheme, setColorScheme } = useColorScheme();
      const computed = useComputedColorScheme();
      useEffect(() => {
        latestState = `${colorScheme}:${resolvedColorScheme}:${computed}`;
        latestSet = setColorScheme;
      });
      return el("span", null, `${colorScheme}:${resolvedColorScheme}:${computed}`);
    }

    const container = env.fakeDocument.createElement("div");
    const root = createRoot(container as unknown as Element);

    act(() => {
      root.render(el(ColorSchemeProvider, { children: el(Probe) }));
    });
    expect(latestState).toBe("dark:dark:dark");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");

    act(() => {
      latestSet!("light");
    });
    expect(env.storage.get(COLOR_SCHEME_STORAGE_KEY)).toBe("light");
    expect(latestState).toBe("light:light:light");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("light");
    expect(env.metaContents.get("color-scheme")).toBe("light");
    expect(env.metaContents.get("theme-color")).toBe(THEME_COLOR_BY_SCHEME.light);

    act(() => {
      env.dispatchQueuedStorage("dark");
    });
    expect(latestState).toBe("light:light:light");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("light");

    env.storage.set(COLOR_SCHEME_STORAGE_KEY, "dark");
    act(() => {
      env.dispatchQueuedStorage("light");
    });
    expect(latestState).toBe("dark:dark:dark");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");

    env.storage.set(COLOR_SCHEME_STORAGE_KEY, "light");
    act(() => {
      env.dispatchQueuedStorage("light", "unrelated-key");
    });
    expect(latestState).toBe("dark:dark:dark");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");

    env.setThrowOnGetItem(true);
    act(() => {
      env.dispatchQueuedStorage("light");
    });
    expect(latestState).toBe("dark:dark:dark");
    expect(env.attrs.get(COLOR_SCHEME_ATTRIBUTE)).toBe("dark");

    act(() => {
      root.unmount();
    });
  });
});
