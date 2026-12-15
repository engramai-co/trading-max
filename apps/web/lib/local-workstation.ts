export function isLocalWorkstationMode(env: NodeJS.ProcessEnv = process.env): boolean {
  const mode = (env.TRADING_MAX_DEPLOYMENT_MODE ?? "local_workstation").trim().toLowerCase();
  return mode === "local_workstation";
}

export function isLoopbackHost(host: string) {
  return host === "localhost" || host === "127.0.0.1" || host === "[::1]";
}
