import { execFileSync } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";

export function requirePdfTextExtraction(browserName: string) {
  test.skip(browserName !== "chromium", "Native PDF capture requires Chromium.");
  try {
    execFileSync("pdftotext", ["-v"], { stdio: "ignore" });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    test.skip(true, "Poppler is needed to inspect PDF text.");
  }
}

export async function printResearchPdf(page: Page, paper: Parameters<Page["pdf"]>[0]) {
  const path = test.info().outputPath(paper?.format === "A4" ? "technical-seasonality-a4.pdf" : "technical-seasonality.pdf");
  await page.pdf({ ...paper, path, printBackground: true });
  const text = execFileSync("pdftotext", ["-layout", path, "-"], { encoding: "utf8" });
  return { path, text };
}

export async function printSeasonality(page: Page, paper: Parameters<Page["pdf"]>[0]) {
  const pdf = await printResearchPdf(page, paper);
  const printed = pdf.text;
  expect(printed).toContain("Monthly seasonality");
  expect(printed).toMatch(/2025\s+[-+−]\d+\.\d+%/);
  expect(printed).toContain("Worst month");
  expect(printed).toContain("Within-year price paths");
  return pdf;
}

export function seasonalityStrokeWidth(pdf: { path: string; text: string }, [red, green, blue]: readonly number[]) {
  const [before, chart] = pdf.text.split("Within-year price paths");
  const plot = chart.split("\f", 2).findIndex((text) => /Mar.*Jul.*Nov/.test(text));
  expect(plot).toBeGreaterThanOrEqual(0);
  const page = before.split("\f").length + plot;
  const bitmap = execFileSync("pdftoppm", ["-f", String(page), "-l", String(page), "-r", "150", pdf.path], {
    maxBuffer: 10 * 1024 * 1024,
  });
  const header = /^P6\s+(\d+)\s+\d+\s+255\n/.exec(bitmap.subarray(0, 64).toString("ascii"));
  if (!header) throw new Error("Could not read the rendered PDF page.");
  const width = Number(header[1]);
  const pixels = bitmap.subarray(header[0].length);
  let left = width, right = -1;
  for (let offset = 0; offset < pixels.length; offset += 3) {
    if (Math.abs(pixels[offset] - red) > 16 ||
        Math.abs(pixels[offset + 1] - green) > 16 ||
        Math.abs(pixels[offset + 2] - blue) > 16) continue;
    const x = (offset / 3) % width;
    left = Math.min(left, x);
    right = Math.max(right, x);
  }
  return Math.max(0, right - left);
}
