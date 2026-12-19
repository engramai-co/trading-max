import type { MetadataRoute } from "next";
import { THEME_COLOR_BY_SCHEME } from "@/lib/color-scheme";

export function GET(request: Request) {
  const english = new URL(request.url).searchParams.get("locale") === "en";
  const manifest: MetadataRoute.Manifest = {
    id: "/",
    name: "Trading Max",
    short_name: "Trading Max",
    description: english ? "Portfolio analytics and investment research." : "投资组合分析与投资研究。",
    lang: english ? "en-GB" : "zh-CN",
    start_url: "/",
    scope: "/",
    display: "standalone",
    background_color: THEME_COLOR_BY_SCHEME.dark,
    theme_color: THEME_COLOR_BY_SCHEME.dark,
    icons: [
      { src: "/icon.svg", sizes: "any", type: "image/svg+xml", purpose: "any" },
      { src: "/brand/trading-max-icon-192.png", sizes: "192x192", type: "image/png", purpose: "any" },
      { src: "/brand/trading-max-icon-512.png", sizes: "512x512", type: "image/png", purpose: "any" },
      { src: "/brand/trading-max-icon-maskable-512.png", sizes: "512x512", type: "image/png", purpose: "maskable" },
    ],
  };
  return Response.json(manifest, {
    headers: { "Content-Type": "application/manifest+json" },
  });
}
