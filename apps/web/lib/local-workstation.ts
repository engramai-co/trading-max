export function isLocalWorkstationMode(env: NodeJS.ProcessEnv = process.env): boolean {
  if ((env.TRADING_MAX_ENV ?? "").trim().toLowerCase() === "desktop-preview") {
    return false;
  }
  const mode = (env.TRADING_MAX_DEPLOYMENT_MODE ?? "local_workstation").trim().toLowerCase();
  return mode === "local_workstation";
}
