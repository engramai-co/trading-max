import { webBuildVersion as version } from "@/lib/web-build";

function routeName() {
  const path = location.pathname;
  return /^\/(account-analysis|analytics|holdings|health|research|review|sectors|settings)?$/.test(path)
    ? path
    : "/other";
}

const initialRoute = routeName();
let remaining = 8;

function report(code: string, value: number, route: string) {
  if (!version || remaining <= 0 || !Number.isFinite(value)) return;
  remaining--;
  void fetch("/api/backend/browser-events", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, route, version, value: Math.min(600000, Math.max(0, Math.round(value))) }),
    keepalive: true,
    referrerPolicy: "no-referrer",
    mode: "same-origin",
  }).catch(() => {});
}

window.addEventListener("error", () => report("script_error", performance.now(), routeName()));
window.addEventListener("unhandledrejection", () => report("promise_error", performance.now(), routeName()));

function observe() {
  void import("next/dist/compiled/web-vitals").then(({ onLCP, onINP, onCLS }) => {
    onLCP(({ value }) => report("LCP", value, initialRoute));
    onINP(({ value }) => report("INP", value, initialRoute));
    onCLS(({ value }) => report("CLS", value * 1000, initialRoute));
  }).catch(() => {});
}

if (document.readyState === "complete") observe();
else window.addEventListener("load", observe, { once: true });
