import { devices, expect, test } from "@playwright/test";
import { largePositions, openLookThrough } from "./look-through-fixtures";

// DOM snapshots instrument main-thread work on all 5,100 rows during profiling.
test.use({ trace: "off" });

test.describe("look-through timing with 5,100 companies", () => {
  test.describe.configure({ mode: "default" });
  test.skip(!process.env.PLAYWRIGHT_BASE_URL, "Set PLAYWRIGHT_BASE_URL to an isolated local web build.");

  for (const layout of ["desktop", "phone"] as const) {
    for (const phase of ["late", "complete"] as const) {
      test(`filtering 5,100 companies stays responsive at 4× CPU on ${layout} (${phase})`, async ({ browser, browserName, baseURL }, testInfo) => {
        test.skip(browserName !== "chromium" || !baseURL || testInfo.project.name !== "desktop",
          "A single Chromium project profiles both viewport and input configurations.");
        test.setTimeout(45_000);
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

          await page.evaluate(() => {
            const tasks: PerformanceEntry[] = [];
            const observer = new PerformanceObserver(entries => tasks.push(...entries.getEntries()));
            observer.observe({ type: "longtask" });
            let started = Infinity;
            let rowsAtInput = 0;
            let pendingAtInput = false;
            let replacedBeforeCleanup = false;
            let staleRowsHidden = false;
            document.addEventListener("input", event => {
              if (!(event.target instanceof HTMLInputElement) || event.target.value !== "L2500") return;
              started = performance.now();
              const active = document.querySelector("[data-company-records]:not([data-company-retired] *)");
              rowsAtInput = Number(active?.getAttribute("data-company-records"));
              pendingAtInput = active?.getAttribute("data-company-batches") === "pending";
            }, true);

            const replacement = new MutationObserver(() => {
              const active = document.querySelector("[data-company-records]:not([data-company-retired] *)");
              const retired = document.querySelector<HTMLElement>("[data-company-retired]");
              if (active?.getAttribute("data-company-records") !== "1" || !retired) return;
              replacedBeforeCleanup = retired.hidden && retired.getAttribute("aria-hidden") === "true" &&
                retired.querySelector("[data-company-records]")?.getAttribute("data-company-records") === String(rowsAtInput);
              const staleRow = retired.querySelector("[data-company-key]");
              staleRowsHidden = staleRow instanceof HTMLElement && !staleRow.checkVisibility();
              replacement.disconnect();
            });
            replacement.observe(document.body, { subtree: true, attributes: true, attributeFilter: ["data-company-retired"] });
            Object.assign(window, { readFilterProfile: () => {
              tasks.push(...observer.takeRecords());
              observer.disconnect();
              replacement.disconnect();
              return { rowsAtInput, pendingAtInput, replacedBeforeCleanup, staleRowsHidden,
                longest: Math.max(0, ...tasks.filter(task => task.startTime + task.duration >= started).map(task => task.duration)) };
            } });
          });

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
          await page.waitForFunction(() => document.querySelector('[data-company-records="1"]') &&
            !document.querySelector("[data-company-retired]"));
          await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));

          const measured = await page.evaluate(() => (window as unknown as { readFilterProfile: () => {
            rowsAtInput: number; pendingAtInput: boolean; replacedBeforeCleanup: boolean; staleRowsHidden: boolean; longest: number;
          } }).readFilterProfile());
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
          const timing = measured.longest ? `longest task ${measured.longest.toFixed(1)} ms` : "no long tasks";
          console.log(`${layout} ${phase}: ${measured.rowsAtInput} mounted, ${timing}`);
          expect(measured.longest).toBeLessThanOrEqual(50);
          await expect(page.getByRole("button", { name: /L2500/ })).toBeVisible();
          await expect(page.getByRole("button", { name: /L0001/ })).toHaveCount(0);
        } finally {
          await context.close();
        }
      });
    }
  }
});
