import type { Metadata } from "next";
import { notFound, redirect } from "next/navigation";

export const dynamic = "force-dynamic";

export async function generateMetadata({ params }: {
  params: Promise<{ page: string[] }>;
}): Promise<Metadata> {
  const { page } = await params;
  return page[0] === "sectors" ? { title: "Markets" } : {};
}

export default async function Page({ params, searchParams }: {
  params: Promise<{ page: string[] }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { page } = await params;
  if (page.length !== 1 || page[0] !== "account-analysis") notFound();
  // An account's review is the review in that account's scope; earlier links keep working.
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(await searchParams)) {
    for (const item of Array.isArray(value) ? value : value == null ? [] : [value]) query.append(key, item);
  }
  if (!query.has("account")) query.set("account", "A");
  if (query.get("reviewView") === "decisions") query.delete("reviewView");
  redirect("/desktop/review?" + query.toString());
}
