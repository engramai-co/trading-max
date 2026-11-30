import type { Metadata } from "next";
import { SectorsWorkspace } from "@/workspace/sectors";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Markets" };

export default function Page() {
  return <SectorsWorkspace />;
}
