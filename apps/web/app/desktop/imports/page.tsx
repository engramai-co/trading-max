import { ImportsWorkspace } from "@/workspace/imports";

export const dynamic = "force-dynamic";

export default function Page() {
  return <ImportsWorkspace demonstration={process.env.TRADING_MAX_ENV === "desktop-preview"} />;
}
