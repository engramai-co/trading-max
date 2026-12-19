export function GET(request: Request) {
  const query = new URL(request.url).searchParams;
  if (!query.has("account")) query.set("account", "A");
  if (query.get("reviewView") === "decisions") query.delete("reviewView");
  return new Response(null, { status: 308, headers: { Location: "/review?" + query.toString() } });
}
