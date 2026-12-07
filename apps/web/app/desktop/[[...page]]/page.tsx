import { notFound, redirect } from "next/navigation";
import { desktopRedirectTarget } from "@/lib/desktop-redirect";

export const dynamic = "force-dynamic";

export default async function Page({
  params,
  searchParams,
}: {
  params: Promise<{ page?: string[] }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { page } = await params;
  const target = desktopRedirectTarget(page, await searchParams);
  if (!target) notFound();
  redirect(target);
}
