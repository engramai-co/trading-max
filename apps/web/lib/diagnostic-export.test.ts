import { expect, it } from "vitest";
import { diagnosticSummary } from "./diagnostic-export";
import type { HealthDetails } from "./types";
import type { DeploymentVersionSummary } from "./health";

it("exports only known status fields, including when data is malformed", () => {
  const privateText = "synthetic-secret /private/home balance GBP 420.01 account 99887766";
  const details = {
    health: {
      status: "ok",
      bootstrapError: privateText,
      queue: { failed: 3, queued: privateText, running: { host: privateText } },
      worker: { host: privateText },
    },
    readiness: { status: privateText },
    errors: [{ scope: "jobs", status: 503, detail: privateText }, { scope: privateText, status: 99887766 }],
    jobs: [{ log: privateText }],
  } as unknown as HealthDetails;
  const versions = {
    components: [
      { kind: "api", version: "1.97.73", healthy: true, id: privateText },
      { kind: privateText, version: privateText, healthy: privateText },
    ],
  } as unknown as DeploymentVersionSummary;
  expect(diagnosticSummary(details, versions)).toEqual({
    format: 1, exportedAt: expect.any(String), service: "ok", readiness: null,
    queue: { queued: null, running: null, failed: 3, succeeded: null, interrupted: null },
    components: [
      { kind: "api", version: "1.97.73", healthy: true },
      { kind: null, version: null, healthy: null },
    ],
    checks: [{ scope: "jobs", status: 503 }, { scope: null, status: null }],
  });
});
