export async function register() {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const [{ startHistoryPrewarm }, { startWebRuntimeTelemetry }] = await Promise.all([
    import("./lib/history-prewarm"),
    import("./lib/web-runtime-server"),
  ]);
  startWebRuntimeTelemetry();
  startHistoryPrewarm();
}
