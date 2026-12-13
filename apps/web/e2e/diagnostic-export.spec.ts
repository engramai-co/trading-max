import { expect, test } from "@playwright/test";

test("diagnostics download requires confirmation and stays local", async ({ page }) => {
  await page.goto("/health");
  const action = page.getByRole("button", { name: /下载脱敏诊断包|Download diagnostics/i });
  const files: string[] = [];
  page.on("download", file => files.push(file.suggestedFilename()));
  page.once("dialog", dialog => dialog.dismiss());
  await action.click();
  expect(files).toHaveLength(0);
  page.once("dialog", dialog => dialog.accept());
  const [file] = await Promise.all([page.waitForEvent("download"), action.click()]);
  expect(files).toEqual(["trading-max-diagnostics.json"]);
  const stream = await file.createReadStream();
  let text = "";
  for await (const chunk of stream) text += chunk.toString();
  expect(Object.keys(JSON.parse(text)).sort()).toEqual([
    "checks", "components", "exportedAt", "format", "queue", "readiness", "service",
  ]);
});
