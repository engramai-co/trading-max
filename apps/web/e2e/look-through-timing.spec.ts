import { devices, expect, test, type Browser } from "@playwright/test";
import { largePositions, openLookThrough } from "./look-through-fixtures";

// DOM snapshots instrument main-thread work on all 5,100 rows during profiling.
test.use({ trace: "off" });

type LongTaskRecord = { startTime: number; duration: number };
type LoafScriptRecord = { startTime: number; duration: number; forcedStyleAndLayoutDuration: number };
type LoafRecord = { startTime: number; duration: number; blockingDuration: number; scripts: LoafScriptRecord[] };
type FilterProfile = {
  rowsAtInput: number;
  pendingAtInput: boolean;
  replacedBeforeCleanup: boolean;
  staleRowsHidden: boolean;
  longest: number;
  tasks: LongTaskRecord[];
  loafs: LoafRecord[];
  loafSupported: boolean;
};

const LONG_TASK_BUDGET_MS = 50;
const HARD_TASK_CAP_MS = 75;
const JITTER_MAX_SCRIPT_MS = 25;
const JITTER_MAX_FORCED_LAYOUT_MS = 5;

function evaluateFilterResponsiveness(measured: FilterProfile):
  | { ok: true; attributed: Array<{ task: number; blocking: number; script: number; forcedLayout: number }> }
  | { ok: false; attributedFailure: boolean; reason: string } {
  const attributed: Array<{ task: number; blocking: number; script: number; forcedLayout: number }> = [];
  for (const task of measured.tasks) {
    if (task.duration <= LONG_TASK_BUDGET_MS) continue;
    if (task.duration > HARD_TASK_CAP_MS) {
      return {
        ok: false,
        attributedFailure: false,
        reason: `longtask ${task.duration.toFixed(1)} ms exceeded ${HARD_TASK_CAP_MS} ms hard cap`,
      };
    }
    if (!measured.loafSupported) {
      return {
        ok: false,
        attributedFailure: true,
        reason: `longtask ${task.duration.toFixed(1)} ms in 50–75 ms band has no LoAF support`,
      };
    }
    const taskEnd = task.startTime + task.duration;
    const overlapping = measured.loafs.filter(loaf =>
      loaf.startTime < taskEnd && loaf.startTime + loaf.duration > task.startTime);
    if (overlapping.length === 0) {
      return {
        ok: false,
        attributedFailure: true,
        reason: `longtask ${task.duration.toFixed(1)} ms in 50–75 ms band has no overlapping LoAF sample`,
      };
    }
    const blocking = Math.max(0, ...overlapping.map(loaf => loaf.blockingDuration));
    const script = Math.max(0, ...overlapping.map(loaf =>
      loaf.scripts.reduce((sum, entry) => sum + entry.duration, 0)));
    const forcedLayout = Math.max(0, ...overlapping.map(loaf =>
      loaf.scripts.reduce((sum, entry) => sum + entry.forcedStyleAndLayoutDuration, 0)));
    if (blocking > 0 || script > JITTER_MAX_SCRIPT_MS || forcedLayout > JITTER_MAX_FORCED_LAYOUT_MS) {
      return {
        ok: false,
        attributedFailure: true,
        reason: `longtask ${task.duration.toFixed(1)} ms in 50–75 ms band attributed to LoAF work (blocking=${blocking.toFixed(1)} ms, script=${script.toFixed(1)} ms, forcedLayout=${forcedLayout.toFixed(1)} ms)`,
      };
    }
    attributed.push({ task: task.duration, blocking, script, forcedLayout });
  }
  return { ok: true, attributed };
}

async function profileLookThroughFilter({
  browser,
  baseURL,
  layout,
  phase,
  independentBusyMs = 0,
}: {
  browser: Browser;
  baseURL: string;
  layout: "desktop" | "phone";
  phase: "late" | "complete";
  independentBusyMs?: number;
}) {
  const phone = layout === "phone";
  const context = await browser.newContext({
    ...(phone ? devices["iPhone 15 Pro"] : devices["Desktop Chrome"]),
    viewport: { width: phone ? 390 : 1440, height: phone ? 844 : 900 }, baseURL,
  });
  try {
    const page = await context.newPage();
    await openLookThrough(page, "en", undefined, largePositions);
    const expand = page.getByRole("button", { name: "Show all 5,100", exact: true });
    const search = page.getByRole("searchbox", { name: "Search underlying holdings" });
    await expand.scrollIntoViewIfNeeded();
    if (!phone) await expand.hover();
    await page.waitForLoadState("networkidle");
    const target = (await expand.boundingBox())!;
    const protocol = await context.newCDPSession(page);
    await protocol.send("Emulation.setCPUThrottlingRate", { rate: 4 });

    await page.evaluate((busyMs) => {
      const tasks: LongTaskRecord[] = [];
      const loafs: LoafRecord[] = [];
      const taskObserver = new PerformanceObserver(entries => {
        for (const entry of entries.getEntries()) {
          tasks.push({ startTime: entry.startTime, duration: entry.duration });
        }
      });
      taskObserver.observe({ type: "longtask" });
      const loafSupported = PerformanceObserver.supportedEntryTypes.includes("long-animation-frame");
      let loafObserver: PerformanceObserver | undefined;
      if (loafSupported) {
        loafObserver = new PerformanceObserver(entries => {
          for (const entry of entries.getEntries()) {
            const loaf = entry as unknown as LoafRecord;
            loafs.push({
              startTime: loaf.startTime,
              duration: loaf.duration,
              blockingDuration: loaf.blockingDuration ?? 0,
              scripts: (loaf.scripts ?? []).map(script => ({
                startTime: script.startTime,
                duration: script.duration,
                forcedStyleAndLayoutDuration: script.forcedStyleAndLayoutDuration ?? 0,
              })),
            });
          }
        });
        loafObserver.observe({ type: "long-animation-frame" });
      }
      let started = Infinity;
      let busyDone = busyMs <= 0;
      let rowsAtInput = 0;
      let pendingAtInput = false;
      let replacedBeforeCleanup = false;
      let replacementMatched = false;
      let staleRowsHidden = false;
      let staleRowsChecked = false;
      document.addEventListener("input", event => {
        if (!(event.target instanceof HTMLInputElement) || event.target.value !== "L2500") return;
        started = performance.now();
        const active = document.querySelector("[data-company-records]:not([data-company-retired] *)");
        rowsAtInput = Number(active?.getAttribute("data-company-records"));
        pendingAtInput = active?.getAttribute("data-company-batches") === "pending";
        if (busyMs > 0) {
          setTimeout(() => {
            const deadline = performance.now() + busyMs;
            while (performance.now() < deadline) {}
            busyDone = true;
          }, 0);
        }
      }, true);

      const replacement = new MutationObserver(() => {
        const active = document.querySelector("[data-company-records]:not([data-company-retired] *)");
        const retired = document.querySelector<HTMLElement>("[data-company-retired]");
        if (active?.getAttribute("data-company-records") !== "1" || !retired) return;
        replacementMatched = true;
        replacedBeforeCleanup = retired.hidden && retired.getAttribute("aria-hidden") === "true" &&
          retired.querySelector("[data-company-records]")?.getAttribute("data-company-records") === String(rowsAtInput);
        const staleRow = retired.querySelector("[data-company-key]");
        replacement.disconnect();
        // Check visibility after the replacement frame paints; calling checkVisibility() inside the
        // commit microtask forces a synchronous ~33 ms pre-paint style check through content-visibility:hidden.
        requestAnimationFrame(() => setTimeout(() => {
          staleRowsHidden = staleRow instanceof HTMLElement && staleRow.isConnected && !staleRow.checkVisibility();
          staleRowsChecked = true;
        }, 0));
      });
      replacement.observe(document.body, { subtree: true, attributes: true, attributeFilter: ["data-company-retired"] });
      Object.assign(window, {
        isFilterProfileReady: () => busyDone && (!replacementMatched || staleRowsChecked) &&
          Boolean(document.querySelector('[data-company-records="1"]')) &&
          !document.querySelector("[data-company-retired]"),
        readFilterProfile: (): FilterProfile => {
        for (const entry of taskObserver.takeRecords()) {
          tasks.push({ startTime: entry.startTime, duration: entry.duration });
        }
        if (loafObserver) {
          for (const entry of loafObserver.takeRecords()) {
            const loaf = entry as unknown as LoafRecord;
            loafs.push({
              startTime: loaf.startTime,
              duration: loaf.duration,
              blockingDuration: loaf.blockingDuration ?? 0,
              scripts: (loaf.scripts ?? []).map(script => ({
                startTime: script.startTime,
                duration: script.duration,
                forcedStyleAndLayoutDuration: script.forcedStyleAndLayoutDuration ?? 0,
              })),
            });
          }
          loafObserver.disconnect();
        }
        taskObserver.disconnect();
        replacement.disconnect();
        const windowTasks = tasks.filter(task => task.startTime + task.duration >= started);
        const windowLoafs = loafs.filter(loaf => loaf.startTime + loaf.duration >= started);
        return {
          rowsAtInput, pendingAtInput, replacedBeforeCleanup, staleRowsHidden,
          longest: Math.max(0, ...windowTasks.map(task => task.duration)),
          tasks: windowTasks,
          loafs: windowLoafs,
          loafSupported,
        };
      } });
    }, independentBusyMs);

    const x = target.x + target.width / 2;
    const y = target.y + target.height / 2;
    if (phone) await page.touchscreen.tap(x, y);
    else await page.mouse.click(x, y);
    await search.evaluate((input: HTMLInputElement) => {
      window.scrollTo({ top: 0, behavior: "instant" });
      input.focus({ preventScroll: true });
    });
    await page.waitForFunction(mode => {
      const active = document.querySelector("[data-company-records]:not([data-company-retired] *)");
      const mounted = Number(active?.getAttribute("data-company-records"));
      const pending = active?.getAttribute("data-company-batches") === "pending";
      return mode === "late" ? pending && mounted >= 4000 : !pending && mounted === 5100;
    }, phase);

    if (phase === "complete") await page.evaluate(() =>
      new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.keyboard.insertText("L2500");
    await page.waitForFunction(() => (window as unknown as { isFilterProfileReady: () => boolean }).isFilterProfileReady());
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));

    const measured = await page.evaluate(() => (window as unknown as { readFilterProfile: () => FilterProfile }).readFilterProfile());
    if (phase === "late") {
      expect(measured.rowsAtInput).toBeGreaterThanOrEqual(4000);
      expect(measured.rowsAtInput).toBeLessThan(5100);
      expect(measured.pendingAtInput).toBe(true);
    } else {
      expect(measured.rowsAtInput).toBe(5100);
      expect(measured.pendingAtInput).toBe(false);
    }
    expect(measured.replacedBeforeCleanup).toBe(true);
    expect(measured.staleRowsHidden).toBe(true);
    await expect(page.getByRole("button", { name: /L2500/ })).toBeVisible();
    await expect(page.getByRole("button", { name: /L0001/ })).toHaveCount(0);
    return measured;
  } finally {
    await context.close();
  }
}

test.describe("look-through timing with 5,100 companies", () => {
  test.describe.configure({ mode: "default" });
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");

  for (const layout of ["desktop", "phone"] as const) {
    for (const phase of ["late", "complete"] as const) {
      test(`filtering 5,100 companies stays responsive at 4× CPU on ${layout} (${phase})`, async ({ browser, browserName, baseURL }, testInfo) => {
        test.skip(browserName !== "chromium" || !baseURL || testInfo.project.name !== "desktop",
          "A single Chromium project profiles both viewport and input configurations.");
        test.setTimeout(45_000);
        const measured = await profileLookThroughFilter({ browser, baseURL: baseURL!, layout, phase });
        const verdict = evaluateFilterResponsiveness(measured);
        const timing = measured.longest ? `longest task ${measured.longest.toFixed(1)} ms` : "no long tasks";
        const attribution = verdict.ok && verdict.attributed.length
          ? ` (LoAF jitter: ${verdict.attributed.map(item =>
              `task=${item.task.toFixed(1)} blocking=${item.blocking.toFixed(1)} script=${item.script.toFixed(1)} forced=${item.forcedLayout.toFixed(1)}`
            ).join("; ")})`
          : "";
        console.log(`${layout} ${phase}: ${measured.rowsAtInput} mounted, ${timing}${attribution}`);
        expect(verdict.ok, verdict.ok ? undefined : verdict.reason).toBe(true);
      });
    }
  }

  test("the 60 ms independent synchronous task negative control fails the responsiveness gate", async ({ browser, browserName, baseURL }, testInfo) => {
    test.skip(browserName !== "chromium" || !baseURL || testInfo.project.name !== "desktop",
      "A single Chromium project profiles both viewport and input configurations.");
    test.setTimeout(45_000);
    const measured = await profileLookThroughFilter({
      browser,
      baseURL: baseURL!,
      layout: "desktop",
      phase: "complete",
      independentBusyMs: 60,
    });
    const verdict = evaluateFilterResponsiveness(measured);
    console.log(`negative control (60 ms independent task): longest ${measured.longest.toFixed(1)} ms -> ${verdict.ok ? "PASS" : verdict.reason}`);
    expect(measured.longest).toBeGreaterThanOrEqual(55);
    expect(verdict.ok).toBe(false);
    if (!verdict.ok && measured.longest <= HARD_TASK_CAP_MS) {
      expect(verdict.attributedFailure).toBe(true);
    }
  });
});
