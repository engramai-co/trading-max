export type PreviewDeploymentMode = "local_workstation" | "personal_tailnet";

export interface PreviewIntegrationsResponse {
  status(): number;
  json(): Promise<unknown>;
}

export interface PreviewRequestClient {
  get(url: string): Promise<PreviewIntegrationsResponse>;
}

export async function resolvePreviewDeploymentMode(
  request: PreviewRequestClient,
  env: NodeJS.ProcessEnv = process.env,
): Promise<PreviewDeploymentMode | null> {
  if (!env.PLAYWRIGHT_BASE_URL) return null;
  const response = await request.get("/api/backend/settings/integrations");
  const status = response.status();
  if (status !== 200) {
    throw new Error(`GET /api/backend/settings/integrations returned HTTP ${status}; expected 200`);
  }
  let payload: unknown;
  try {
    payload = await response.json();
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    throw new Error(`GET /api/backend/settings/integrations returned invalid JSON: ${detail}`);
  }
  const mode =
    payload && typeof payload === "object" && "deploymentMode" in payload
      ? (payload as { deploymentMode?: unknown }).deploymentMode
      : undefined;
  if (mode !== "local_workstation" && mode !== "personal_tailnet") {
    throw new Error(
      `GET /api/backend/settings/integrations returned missing or unknown deploymentMode: ${String(mode)}`,
    );
  }
  return mode;
}

export async function evaluateLocalWorkstationGate(
  request: PreviewRequestClient,
  skip: (condition: boolean, reason: string) => void,
  env: NodeJS.ProcessEnv = process.env,
): Promise<void> {
  const mode = await resolvePreviewDeploymentMode(request, env);
  if (mode === null) {
    skip(true, "Requires a synthetic local web preview.");
    return;
  }
  if (mode === "personal_tailnet") {
    skip(true, "Local first-sync onboarding is disabled in personal_tailnet mode.");
  }
}
