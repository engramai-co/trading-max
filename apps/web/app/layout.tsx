import type { Metadata, Viewport } from "next";
import { connection } from "next/server";
import { ColorSchemeScript } from "@/components/color-scheme-script";
import { colorSchemeHtmlProps, DEFAULT_COLOR_SCHEME, THEME_COLOR_BY_SCHEME } from "@/lib/color-scheme";
import { desktopSnapshotCache, snapshotCacheScope } from "@/lib/snapshot-cache-server";

import { PresentationShell } from "@/workspace/presentation-shell";
import { SettingsDraftProvider } from "@/workspace/settings-draft-provider";
import { LocaleProvider } from "@/components/locale-provider";
import { TradingMaxProvider } from "@/ui/provider";

import "./globals.css";

export const metadata: Metadata = {
  title: {
    default: "Trading Max",
    template: "%s · Trading Max",
  },
  description: "Portfolio analytics and investment research.",
  // iOS ignores SVG touch icons and reads the home-screen title from this metadata. Declaring icons here
  // replaces the file-based app/icon.svg link, so the browser icon is listed explicitly too.
  icons: {
    icon: [{ url: "/icon.svg", type: "image/svg+xml", sizes: "any" }],
    apple: [{ url: "/brand/trading-max-apple-touch-icon.png", sizes: "180x180", type: "image/png" }],
  },
  appleWebApp: {
    capable: true,
    title: "Trading Max",
    statusBarStyle: "default",
  },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
};

// The shell's sticky chrome, document scrollport and jump targets share these dimensions.
const shellScrollClass = [
  "[--mx-action-size:40px] pointer-coarse:[--mx-action-size:44px] motion-reduce:scroll-auto",
  "[--shell-safe-top:env(safe-area-inset-top,0px)] [--shell-safe-right:env(safe-area-inset-right,0px)] [--shell-safe-bottom:env(safe-area-inset-bottom,0px)] [--shell-safe-left:env(safe-area-inset-left,0px)]",
  "[--shell-topbar-height:56px] [--shell-sticky-height:var(--shell-topbar-height)] [--shell-dock-clearance:0px]",
  "[--shell-anchor-gap:max(0px,calc(80px+var(--shell-safe-top)-var(--shell-topbar-height)))]",
  "has-[.mx-app]:[scroll-padding-block:var(--shell-topbar-height)_var(--shell-dock-clearance)]",
  "dock-viewport:[--shell-topbar-height:calc(64px+var(--shell-safe-top))] dock-viewport:[--mx-mobile-dock-height:68px] dock-viewport:[--shell-dock-clearance:max(var(--shell-measured-dock-height,0px),calc(var(--mx-mobile-dock-height)+var(--shell-safe-bottom)))]",
  "landscape-dock:[--mx-mobile-dock-height:48px]",
  // A portal menu keeps the sticky bar and its anchor visible while focus is inside the menu.
  "landscape-dock:[&:not([data-desktop-chrome=overlay],:has(.mx-topbar-more[aria-expanded=true])):has(.mx-topbar[data-scroll-down]:not(:focus-within))]:[--shell-sticky-height:0px]",
  "data-[desktop-chrome=overlay]:[--shell-topbar-height:28px]",
  "data-[desktop-chrome=overlay]:has-[.mx-desktop-app_.mx-topbar_:is(.mx-assistant-trigger,.mx-tag)]:[--shell-topbar-height:69px]",
  "data-[desktop-chrome=overlay]:has-[.mx-desktop-app_.mx-topbar_:is(.mx-assistant-trigger,.mx-tag)]:pointer-coarse:[--shell-topbar-height:73px]",
].join(" ");

export default async function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  await connection();
  const scope = snapshotCacheScope();
  const desktopCache = await desktopSnapshotCache(scope);
  return (
    <html
      lang="zh-CN"
      className={shellScrollClass}
      data-locale="zh"
      data-scroll-behavior="smooth"
      {...colorSchemeHtmlProps}
    >
      <head>
        {/* React hoists and matches meta elements by content. Keep the paint-time
            hints outside that reconciliation so hydration cannot duplicate them. */}
        <noscript dangerouslySetInnerHTML={{
          __html: `<meta name="color-scheme" content="light dark"><meta name="theme-color" content="${THEME_COLOR_BY_SCHEME.dark}">`,
        }} />
        <ColorSchemeScript defaultColorScheme={DEFAULT_COLOR_SCHEME} overviewScope={scope} />
      </head>
      <body className="[:where(&_[data-assistant-evidence])]:[outline:2px_solid_var(--ring)] [:where(&_[data-assistant-evidence])]:outline-offset-3 [:where(&_[data-assistant-evidence])]:[scroll-margin-top:70px]">
        <TradingMaxProvider key={scope} scope={scope} desktopCache={desktopCache}>
          <LocaleProvider>
            <SettingsDraftProvider>
              <PresentationShell localWorkspace={Boolean(process.env.TRADING_MAX_DESKTOP_WORKSPACE_ID)} demonstration={process.env.TRADING_MAX_ENV === "desktop-preview"}>{children}</PresentationShell>
            </SettingsDraftProvider>
          </LocaleProvider>
        </TradingMaxProvider>
      </body>
    </html>
  );
}
