const DIRECT_PAGES = new Set([
  "holdings",
  "analytics",
  "sectors",
  "research",
  "review",
  "settings",
]);

export function desktopRedirectTarget(
  segments: readonly string[] | undefined,
  searchParams: Record<string, string | string[] | undefined> = {},
): string | null {
  const parts = segments ?? [];
  if (parts.length > 1) return null;
  const page = parts[0] ?? "";
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(searchParams)) {
    for (const item of Array.isArray(value) ? value : value == null ? [] : [value]) {
      query.append(key, item);
    }
  }
  let target: string;
  if (page === "") {
    target = "/";
  } else if (DIRECT_PAGES.has(page)) {
    target = "/" + page;
  } else if (page === "activity") {
    target = "/settings";
    query.set("tab", "accounts");
  } else if (page === "imports") {
    target = "/settings";
    if (!query.has("tab")) query.set("tab", "accounts");
  } else if (page === "account-analysis") {
    target = "/review";
    if (!query.has("account")) query.set("account", "A");
    if (query.get("reviewView") === "decisions") query.delete("reviewView");
  } else {
    return null;
  }
  const suffix = query.toString();
  return suffix ? `${target}?${suffix}` : target;
}
