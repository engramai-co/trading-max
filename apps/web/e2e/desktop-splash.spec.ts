import { resolve } from "node:path";
import { expect, test } from "@playwright/test";

test("reduced motion keeps a visible stationary indeterminate connection indicator", async ({ page, isMobile }) => {
  test.skip(isMobile, "The native splash is a desktop surface.");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.setContent('<progress class="progress" aria-label="Connection progress"></progress>');
  await page.addStyleTag({ path: resolve("../desktop/splash/style.css") });
  const indicator = page.getByRole("progressbar", { name: "Connection progress" });
  await expect(indicator).toBeVisible();
  await expect(indicator).not.toHaveAttribute("value");
  await expect(indicator).toHaveCSS("height", "3px");
  await expect(indicator).toHaveCSS("background-image", /linear-gradient/);
  await expect(indicator).toHaveCSS("animation-name", "none");
});

test("light App focus rings clear 3:1 on the connection surface and the Settings rail", async ({ page, isMobile }) => {
  test.skip(isMobile, "The native splash is a desktop surface.");
  await page.emulateMedia({ colorScheme: "light" });
  await page.setContent('<main><button>Connect</button></main><nav class="preferences-sidebar"><button class="nav-item">Settings</button></nav>');
  await page.addStyleTag({ path: resolve("../desktop/splash/style.css") });
  await page.addStyleTag({ path: resolve("../desktop/splash/settings.css") });
  for (const name of ["Connect", "Settings"]) {
    const button = page.getByRole("button", { name });
    await page.keyboard.press("Tab");
    await expect(button).toBeFocused();
    const contrast = await button.evaluate(el => {
      const luminance = (color: string) => {
        const [r, g, b] = color.match(/\d+/g)!.map(channel => Number(channel) / 255)
          .map(channel => channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4);
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
      };
      const focus = luminance(getComputedStyle(el).outlineColor);
      const surface = luminance(getComputedStyle(el.closest("nav") ?? document.documentElement).backgroundColor);
      return (Math.max(focus, surface) + 0.05) / (Math.min(focus, surface) + 0.05);
    });
    expect(contrast).toBeGreaterThanOrEqual(3);
  }
});
