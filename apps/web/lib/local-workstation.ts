export function isLocalWorkstationMode(env: NodeJS.ProcessEnv = process.env): boolean {
  const mode = (env.TRADING_MAX_DEPLOYMENT_MODE ?? "local_workstation").trim().toLowerCase();
  return mode === "local_workstation";
}
