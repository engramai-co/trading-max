import { describe, expect, it } from "vitest";
import { GET } from "./route";

describe("web app manifest", () => {
  it.each([
    ["", "zh-CN", "投资组合分析与投资研究。"],
    ["?locale=zh", "zh-CN", "投资组合分析与投资研究。"],
    ["?locale=en", "en-GB", "Portfolio analytics and investment research."],
  ])("matches the interface language for %s", async (query, lang, description) => {
    const response = GET(new Request("https://example.test/manifest.webmanifest" + query));
    expect(response.headers.get("content-type")).toBe("application/manifest+json");
    expect(await response.json()).toMatchObject({ id: "/", start_url: "/", lang, description });
  });
});
