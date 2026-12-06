import { afterEach, describe, expect, it, vi } from "vitest";
import { PHASE_DEVELOPMENT_SERVER, PHASE_PRODUCTION_BUILD } from "next/constants";

vi.mock("server-only", () => ({}));

import nextConfig from "../next.config";
import { GET as getBackendHealth } from "../app/api/backend/health/route";
import { deriveHealthDecision, evaluateDeploymentVersions } from "./health";
import { loadHealthDetails } from "./health-server";
import type { HealthDetails, HealthWorker, RuntimeComponentStatus } from "./types";

const MATCHING_COMMIT = "1111222233334444555566667777888899990000";
const OTHER_COMMIT = "bbbb222233334444555566667777888899990000";

function makeComponent(
  overrides: Partial<RuntimeComponentStatus> = {},
): RuntimeComponentStatus {
  return {
    version: "1.97.10",
    gitCommit: MATCHING_COMMIT,
    buildTime: "2026-12-03T07:00:00Z",
    startedAt: "2026-12-03T07:05:00Z",
    ...overrides,
  };
}

function makeWorker(overrides: Partial<HealthWorker> = {}): HealthWorker {
  return {
    worker_id: "worker-1",
    status: "idle",
    started_at: "2026-12-03T07:05:02Z",
    last_seen_at: "2026-12-03T08:00:00Z",
    current_job_id: null,
    worker_version: "durable-worker-lanes-v1",
    pid: 1001,
    host: "mac-studio",
    age_seconds: 5,
    healthy: true,
    version: "1.97.10",
    git_commit: MATCHING_COMMIT,
    build_time: "2026-12-03T07:00:00Z",
    lease_seconds: 300,
    lanes: [
      {
        lane: "main",
        worker_id: "worker-1",
        status: "idle",
        healthy: true,
        age_seconds: 5,
        lease_seconds: 300,
      },
      {
        lane: "live",
        worker_id: "worker-1-live",
        status: "idle",
        healthy: true,
        age_seconds: 6,
        lease_seconds: 300,
      },
    ],
    ...overrides,
  };
}

function makeDetails(overrides: {
  checkedAt?: string;
  web?: RuntimeComponentStatus | null;
  api?: RuntimeComponentStatus | null;
  worker?: HealthWorker | null;
  workers?: HealthWorker[];
} = {}): HealthDetails {
  const checkedAt = overrides.checkedAt ?? "2026-12-03T08:05:00Z";
  const worker = overrides.worker === undefined ? makeWorker() : overrides.worker;
  return {
    checkedAt,
    health: {
      status: "ok",
      service: "trading_max-api",
      latestRunId: "run-1",
      bootstrapError: null,
      activeJobId: null,
      writeAuthEnabled: false,
      queue: { queued: 0, running: 0, succeeded: 1, failed: 0, interrupted: 0, last_success_at: null },
      worker,
      workers: overrides.workers,
      api: overrides.api === undefined ? makeComponent() : overrides.api,
      web: overrides.web === undefined ? makeComponent({ buildTime: "2026-12-03T07:00:04Z" }) : overrides.web,
      artifactAgeSeconds: 60,
    },
    readiness: {
      status: "ready",
      service: "trading_max-api",
      latestRunId: "run-1",
      bootstrapError: null,
      worker,
      queue: { queued: 0, running: 0, succeeded: 1, failed: 0, interrupted: 0, last_success_at: null },
    },
    refresh: null,
    jobs: [],
    errors: [],
  };
}

describe("deployment version evaluation and grace window", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("matches single-version web, api, and worker components even if build times differ by seconds", () => {
    const details = makeDetails();
    const summary = evaluateDeploymentVersions(details);
    expect(summary.status).toBe("matched");
    expect(summary.mismatch).toBe(false);
    expect(summary.settling).toBe(false);

    const decision = deriveHealthDecision(details);
    expect(decision.tone).toBe("ready");
    expect(decision.serviceHealthy).toBe(true);
    expect(decision.versionMismatch).toBe(false);
  });

  it("holds a 30-second deploy grace window without raising a false alarm", () => {
    const settling = makeDetails({
      checkedAt: "2026-12-03T08:00:20Z",
      web: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: "2026-12-03T07:00:00Z" }),
      api: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: "2026-12-03T08:00:05Z" }),
      worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: "2026-12-03T08:00:08Z" }),
    });
    const settlingDecision = deriveHealthDecision(settling);
    expect(settlingDecision.versions.status).toBe("settling");
    expect(settlingDecision.versions.graceRemainingSeconds).toBe(15);
    expect(settlingDecision.versionMismatch).toBe(false);
    expect(settlingDecision.tone).toBe("ready");
    expect(settlingDecision.serviceHealthy).toBe(true);

    // After the 30-second window expires, flag mismatch while keeping serviceHealthy intact.
    const expired = { ...settling, checkedAt: "2026-12-03T08:00:45Z" };
    const mismatchDecision = deriveHealthDecision(expired);
    expect(mismatchDecision.versions.status).toBe("mismatch");
    expect(mismatchDecision.versionMismatch).toBe(true);
    expect(mismatchDecision.tone).toBe("degraded");
    expect(mismatchDecision.serviceHealthy).toBe(true);
    expect(mismatchDecision.semanticKey).not.toBe(settlingDecision.semanticKey);
  });

  it("detects mixed deployments sharing the same version string but different git commits", () => {
    const details = makeDetails({
      checkedAt: "2026-12-03T08:10:00Z",
      api: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: "2026-12-03T08:00:00Z" }),
      worker: makeWorker({ version: "1.97.10", git_commit: OTHER_COMMIT, started_at: "2026-12-03T08:00:00Z" }),
    });
    const decision = deriveHealthDecision(details);
    expect(decision.versions.status).toBe("mismatch");
    expect(decision.versionMismatch).toBe(true);
    expect(decision.tone).toBe("degraded");
  });

  it("ignores stopped historical workers and tolerates older components lacking metadata", () => {
    const stoppedOldWorker = makeWorker({
      worker_id: "worker-old",
      status: "stopped",
      healthy: false,
      version: "1.96.0",
      git_commit: OTHER_COMMIT,
    });
    const activeWorker = makeWorker({ worker_id: "worker-new", status: "idle", healthy: true });
    const withStopped = makeDetails({ workers: [activeWorker, stoppedOldWorker] });
    expect(evaluateDeploymentVersions(withStopped).status).toBe("matched");

    const allMissing = makeDetails({
      web: null,
      api: null,
      worker: makeWorker({ version: null, git_commit: null, build_time: null, lease_seconds: null }),
    });
    const missingDecision = deriveHealthDecision(allMissing);
    expect(missingDecision.versions.status).toBe("unknown");
    expect(missingDecision.versionMismatch).toBe(false);
    expect(missingDecision.tone).toBe("ready");
  });

  it("marks stale workers degraded without suppressing their version and lease identity", () => {
    const details = makeDetails({
      worker: makeWorker({
        healthy: false,
        age_seconds: 600,
        lease_seconds: 450,
        sqlite: null,
      }),
    });
    const decision = deriveHealthDecision(details);
    expect(decision.serviceHealthy).toBe(false);
    expect(decision.tone).toBe("degraded");
    expect(decision.versions.status).toBe("matched");
    expect(decision.versions.components.find((c) => c.kind === "worker")?.leaseSeconds).toBe(450);
  });

  it("injects build metadata during Next production builds and proxies it on /api/backend/health", async () => {
    vi.stubEnv("TRADING_MAX_BUILD_VERSION", "1.97.10");
    vi.stubEnv("TRADING_MAX_BUILD_COMMIT", MATCHING_COMMIT);
    vi.stubEnv("TRADING_MAX_BUILD_TIME", "2026-12-03T07:00:00Z");

    const built = nextConfig(PHASE_PRODUCTION_BUILD);
    expect(built.env?.NEXT_PUBLIC_TRADING_MAX_WEB_VERSION).toBe("1.97.10");
    expect(built.env?.NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT).toBe(MATCHING_COMMIT);
    expect(built.env?.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME).toBe("2026-12-03T07:00:00Z");

    vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://127.0.0.1:8421");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID", "web-build-uuid");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL) => {
        const target = String(input);
        if (target.endsWith("/health") || target.endsWith("/health?include_freshness=true")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              service: "trading_max-api",
              latestRunId: "run-1",
              bootstrapError: null,
              activeJobId: null,
              writeAuthEnabled: false,
              queue: { queued: 0, running: 0, succeeded: 1, failed: 0, interrupted: 0, last_success_at: null },
              worker: makeWorker(),
              api: makeComponent(),
              web: null,
              artifactAgeSeconds: 10,
            }),
            {
              status: 200,
              headers: {
                "content-type": "application/json",
                "server-timing": "upstream;dur=2.1",
              },
            },
          );
        }
        return new Response(
          JSON.stringify({
            status: "ready",
            service: "trading_max-api",
            latestRunId: "run-1",
            bootstrapError: null,
            worker: makeWorker(),
            queue: {},
            jobs: [],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }),
    );

    const proxied = await getBackendHealth(new Request("http://127.0.0.1:3413/api/backend/health"));
    expect(proxied.status).toBe(200);
    expect(proxied.headers.get("cache-control")).toBe("private, no-store");
    expect(proxied.headers.get("x-trading-max-web-build")).toBe("web-build-uuid");
    expect(proxied.headers.get("server-timing")).toContain("upstream;dur=2.1");

    const proxiedJson = (await proxied.json()) as { web?: RuntimeComponentStatus };
    expect(proxiedJson.web?.version).toBe("1.97.10");
    expect(proxiedJson.web?.gitCommit).toBe(MATCHING_COMMIT);
    expect(proxiedJson.web?.buildTime).toBe("2026-12-03T07:00:00Z");
    expect(proxiedJson.web?.buildId).toBe("web-build-uuid");
    expect(proxiedJson.web?.startedAt).toBeTruthy();

    const details = await loadHealthDetails({ includeOutcomes: false });
    expect(details.health?.web?.version).toBe("1.97.10");
    expect(details.web?.gitCommit).toBe(MATCHING_COMMIT);
  });

  it("ignores stale non-stopped workers and keeps active-pair grace bound to differing components (P2.1)", () => {
    // Counterexample 1: old worker stopped heartbeating 30m ago (still 'idle', healthy=false),
    // while active web, api, and replacement worker match on 1.97.10.
    const staleOldWorker = makeWorker({
      worker_id: "worker-old",
      status: "idle",
      healthy: false,
      age_seconds: 1800,
      version: "1.97.9",
      git_commit: OTHER_COMMIT,
      lanes: [
        { lane: "main", worker_id: "worker-old", status: "idle", healthy: false, age_seconds: 1800, lease_seconds: 300 },
        { lane: "live", worker_id: "worker-old-live", status: "idle", healthy: false, age_seconds: 1800, lease_seconds: 300 },
      ],
    });
    const liveReplacement = makeWorker({
      worker_id: "worker-new",
      status: "idle",
      healthy: true,
      age_seconds: 5,
      version: "1.97.10",
      git_commit: MATCHING_COMMIT,
    });
    const staleDetails = makeDetails({
      workers: [liveReplacement, staleOldWorker],
      worker: liveReplacement,
    });
    const staleSummary = evaluateDeploymentVersions(staleDetails);
    expect(staleSummary.status).toBe("matched");
    expect(staleSummary.mismatch).toBe(false);
    expect(staleSummary.components.some((c) => c.id === "worker-old")).toBe(true);
    const staleDecision = deriveHealthDecision(staleDetails);
    expect(staleDecision.versionMismatch).toBe(false);
    expect(staleDecision.tone).toBe("ready");

    // Worker whose main lane heartbeat is fresh still counts as live even if live lane is stopped.
    const mainFreshLiveStopped = makeWorker({
      worker_id: "worker-main-ok",
      status: "idle",
      healthy: false,
      live_status: "stopped",
      live_healthy: false,
      version: "1.97.9",
      git_commit: OTHER_COMMIT,
      started_at: "2026-12-03T06:00:00Z",
      lanes: [
        { lane: "main", worker_id: "worker-main-ok", status: "idle", healthy: true, age_seconds: 4, lease_seconds: 300 },
        { lane: "live", worker_id: "worker-main-ok-live", status: "stopped", healthy: false, age_seconds: 2, lease_seconds: 300 },
      ],
    });
    expect(
      evaluateDeploymentVersions(
        makeDetails({
          checkedAt: "2026-12-03T08:05:00Z",
          worker: mainFreshLiveStopped,
          workers: [mainFreshLiveStopped],
        }),
      ).status,
    ).toBe("mismatch");

    // Counterexample 2: web & api have a 2h version mismatch while a 3rd worker restarts every 20s.
    for (const checkOffsetSeconds of [0, 20, 40, 60]) {
      const checkedAt = new Date(Date.parse("2026-12-03T08:00:00Z") + checkOffsetSeconds * 1000).toISOString();
      const workerStartedAt = new Date(
        Date.parse("2026-12-03T08:00:00Z") + Math.max(0, checkOffsetSeconds - 5) * 1000,
      ).toISOString();
      const persistentDivergence = makeDetails({
        checkedAt,
        web: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: "2026-12-03T06:00:00Z" }),
        api: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: "2026-12-03T06:00:00Z" }),
        worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: workerStartedAt }),
      });
      const evalResult = evaluateDeploymentVersions(persistentDivergence);
      expect(evalResult.status).toBe("mismatch");
      expect(evalResult.settling).toBe(false);
    }
  });

  it("never reports matched when active components lack comparable identities and prioritizes confirmed conflicts (P2.2)", () => {
    // Counterexample 1: healthy legacy worker without version/commit while web & api match -> unknown, not degraded.
    const legacyHealthyWorker = makeWorker({
      worker_id: "worker-legacy",
      healthy: true,
      version: null,
      git_commit: null,
      build_time: null,
      lease_seconds: null,
    });
    const withLegacyWorker = makeDetails({ worker: legacyHealthyWorker, workers: [legacyHealthyWorker] });
    const legacySummary = evaluateDeploymentVersions(withLegacyWorker);
    expect(legacySummary.status).toBe("unknown");
    expect(legacySummary.mismatch).toBe(false);
    const legacyDecision = deriveHealthDecision(withLegacyWorker);
    expect(legacyDecision.tone).toBe("ready");

    // Counterexample 2: web has only version, api has only commit -> unknown, not matched.
    const disjointFields = makeDetails({
      web: makeComponent({ version: "1.97.10", gitCommit: null }),
      api: makeComponent({ version: null, gitCommit: MATCHING_COMMIT }),
      worker: null,
      workers: [],
    });
    expect(evaluateDeploymentVersions(disjointFields).status).toBe("unknown");

    // One component lacks gitCommit while the other has version+commit -> unknown, not matched.
    const partialCommitMissing = makeDetails({
      web: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT }),
      api: makeComponent({ version: "1.97.10", gitCommit: null }),
      worker: null,
      workers: [],
    });
    expect(evaluateDeploymentVersions(partialCommitMissing).status).toBe("unknown");

    // Confirmed conflict still wins even if another active worker lacks metadata.
    const conflictPlusLegacy = makeDetails({
      checkedAt: "2026-12-03T08:10:00Z",
      web: makeComponent({ version: "1.97.9", gitCommit: null, startedAt: "2026-12-03T07:00:00Z" }),
      api: makeComponent({ version: "1.97.10", gitCommit: null, startedAt: "2026-12-03T07:00:00Z" }),
      worker: legacyHealthyWorker,
      workers: [legacyHealthyWorker],
    });
    expect(evaluateDeploymentVersions(conflictPlusLegacy).status).toBe("mismatch");
  });

  it("uses embedded production web identity over runtime env and prefers answering web identity (P2.3)", async () => {
    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "embedded-build-uuid",
      webBuildVersion: "1.97.10",
      webBuildCommit: MATCHING_COMMIT,
      webBuildTime: "2026-12-03T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("TRADING_MAX_BUILD_VERSION", "9.9.9");
    vi.stubEnv("TRADING_MAX_BUILD_COMMIT", OTHER_COMMIT);
    vi.stubEnv("TRADING_MAX_BUILD_TIME", "1999-01-01T00:00:00Z");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_VERSION", "9.9.9");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT", OTHER_COMMIT);
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME", "1999-01-01T00:00:00Z");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID", "spoofed-build-id");
    vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://127.0.0.1:8421");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL) => {
        const target = String(input);
        if (target.endsWith("/health") || target.endsWith("/health?include_freshness=true")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              service: "trading_max-api",
              latestRunId: "run-1",
              bootstrapError: null,
              activeJobId: null,
              writeAuthEnabled: false,
              queue: { queued: 0, running: 0, succeeded: 1, failed: 0, interrupted: 0, last_success_at: null },
              worker: makeWorker(),
              api: makeComponent(),
              // Upstream API reports an outdated web identity; answering web must prefer its own.
              web: makeComponent({ version: "1.97.8", gitCommit: OTHER_COMMIT, buildId: "stale-upstream-web" }),
              artifactAgeSeconds: 10,
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({ status: "ready", service: "trading_max-api", latestRunId: "run-1", bootstrapError: null, worker: makeWorker(), queue: {}, jobs: [] }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }),
    );

    try {
      const { loadHealthDetails: loadFresh, webComponentRuntimeStatus: webStatusFresh } = await import("./health-server");
      const { GET: getFreshHealth } = await import("../app/api/backend/health/route");

      const own = webStatusFresh();
      expect(own?.version).toBe("1.97.10");
      expect(own?.gitCommit).toBe(MATCHING_COMMIT);
      expect(own?.buildTime).toBe("2026-12-03T07:00:00Z");
      expect(own?.buildId).toBe("embedded-build-uuid");

      const proxied = await getFreshHealth(new Request("http://127.0.0.1:3413/api/backend/health"));
      expect(proxied.headers.get("x-trading-max-web-build")).toBe("embedded-build-uuid");
      const proxiedPayload = (await proxied.json()) as { web?: RuntimeComponentStatus };
      expect(proxiedPayload.web?.version).toBe("1.97.10");
      expect(proxiedPayload.web?.buildId).toBe("embedded-build-uuid");

      const details = await loadFresh({ includeOutcomes: false });
      expect(details.web?.version).toBe("1.97.10");
      expect(details.health?.web?.version).toBe("1.97.10");
      expect(details.health?.web?.buildId).toBe("embedded-build-uuid");
    } finally {
      vi.doUnmock("./web-build");
      vi.resetModules();
    }

    // Even when evaluateDeploymentVersions receives both answering details.web and an outdated
    // health.web, the answering web identity takes precedence and dev config avoids git.
    const devConfig = nextConfig(PHASE_DEVELOPMENT_SERVER);
    expect(devConfig.env?.NEXT_PUBLIC_TRADING_MAX_WEB_VERSION).toBeTruthy();
    expect(devConfig.env?.NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT).toBe("");
    expect(devConfig.env?.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME).toBe("");

    const answeringWins = evaluateDeploymentVersions({
      ...makeDetails({
        checkedAt: "2026-12-03T08:10:00Z",
        web: makeComponent({ version: "1.97.8", gitCommit: OTHER_COMMIT, startedAt: "2026-12-03T07:00:00Z" }),
      }),
      web: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: "2026-12-03T07:00:00Z" }),
    });
    expect(answeringWins.status).toBe("matched");
    expect(answeringWins.components.find((c) => c.kind === "web")?.version).toBe("1.97.10");
  });

  it("never reports matched when web or responding api identity objects are completely missing (round 2 P2.3)", () => {
    // Counterexample 1: web & worker match, while responding legacy API omits both api and sqlite.
    const missingApiObject = makeDetails({
      web: makeComponent(),
      api: null,
      worker: makeWorker(),
    });
    const missingApiSummary = evaluateDeploymentVersions(missingApiObject);
    expect(missingApiSummary.status).toBe("unknown");
    expect(missingApiSummary.mismatch).toBe(false);
    expect(missingApiSummary.settling).toBe(false);
    expect(missingApiSummary.missingMetadataIds).toContain("api");
    const missingApiDecision = deriveHealthDecision(missingApiObject);
    expect(missingApiDecision.tone).toBe("ready");
    expect(missingApiDecision.serviceHealthy).toBe(true);
    expect(missingApiDecision.versionMismatch).toBe(false);

    // Counterexample 2: api & worker match, while web identity object is completely missing.
    const missingWebObject = makeDetails({
      web: null,
      api: makeComponent(),
      worker: makeWorker(),
    });
    const missingWebSummary = evaluateDeploymentVersions(missingWebObject);
    expect(missingWebSummary.status).toBe("unknown");
    expect(missingWebSummary.mismatch).toBe(false);
    expect(missingWebSummary.settling).toBe(false);
    const missingWebDecision = deriveHealthDecision(missingWebObject);
    expect(missingWebDecision.tone).toBe("ready");
    expect(missingWebDecision.serviceHealthy).toBe(true);
    expect(missingWebDecision.versionMismatch).toBe(false);

    // Confirmed conflicts still take precedence when a different component's whole object is missing.
    const conflictWithoutWeb = makeDetails({
      checkedAt: "2026-12-03T08:10:00Z",
      web: null,
      api: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: "2026-12-03T07:00:00Z" }),
      worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: "2026-12-03T07:00:00Z" }),
    });
    expect(evaluateDeploymentVersions(conflictWithoutWeb).status).toBe("mismatch");

    const conflictWithoutApi = makeDetails({
      checkedAt: "2026-12-03T08:10:00Z",
      web: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: "2026-12-03T07:00:00Z" }),
      api: null,
      worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: "2026-12-03T07:00:00Z" }),
    });
    expect(evaluateDeploymentVersions(conflictWithoutApi).status).toBe("mismatch");
  });

  it("uses verifiable startedAt from a differing pair when the peer omits startedAt (round 2 P2.4)", () => {
    // Counterexample: web omits optional startedAt (null), api just started 2s ago on the new version.
    const rollingAt2s = makeDetails({
      checkedAt: "2026-12-03T08:00:02Z",
      web: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: null }),
      api: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: "2026-12-03T08:00:00Z" }),
      worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: "2026-12-03T08:00:00Z" }),
    });
    const at2s = evaluateDeploymentVersions(rollingAt2s);
    expect(at2s.status).toBe("settling");
    expect(at2s.mismatch).toBe(false);
    expect(at2s.settling).toBe(true);
    expect(at2s.graceRemainingSeconds).toBe(28);
    const decisionAt2s = deriveHealthDecision(rollingAt2s);
    expect(decisionAt2s.tone).toBe("ready");
    expect(decisionAt2s.versionMismatch).toBe(false);

    // Same pair at 31s expires past the 30s grace window and surfaces mismatch.
    const rollingAt31s = { ...rollingAt2s, checkedAt: "2026-12-03T08:00:31Z" };
    const at31s = evaluateDeploymentVersions(rollingAt31s);
    expect(at31s.status).toBe("mismatch");
    expect(at31s.mismatch).toBe(true);
    expect(at31s.settling).toBe(false);
    const decisionAt31s = deriveHealthDecision(rollingAt31s);
    expect(decisionAt31s.tone).toBe("degraded");
    expect(decisionAt31s.versionMismatch).toBe(true);

    // When BOTH sides of a differing pair lack startedAt, fall back conservatively to mismatch
    // even if a third component started 2s ago.
    const bothMissingStartedAt = makeDetails({
      checkedAt: "2026-12-03T08:00:02Z",
      web: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: null }),
      api: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: null }),
      worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: "2026-12-03T08:00:00Z" }),
    });
    expect(evaluateDeploymentVersions(bothMissingStartedAt).status).toBe("mismatch");

    // Unrelated 3rd worker restarting every 20s still cannot mask a long-running divergence
    // even when one of the diverged peers omits startedAt.
    for (const checkOffsetSeconds of [0, 20, 40, 60]) {
      const checkedAt = new Date(Date.parse("2026-12-03T08:00:00Z") + checkOffsetSeconds * 1000).toISOString();
      const workerStartedAt = new Date(
        Date.parse("2026-12-03T08:00:00Z") + Math.max(0, checkOffsetSeconds - 5) * 1000,
      ).toISOString();
      const persistentWithNullPeer = makeDetails({
        checkedAt,
        web: makeComponent({ version: "1.97.9", gitCommit: OTHER_COMMIT, startedAt: null }),
        api: makeComponent({ version: "1.97.10", gitCommit: MATCHING_COMMIT, startedAt: "2026-12-03T06:00:00Z" }),
        worker: makeWorker({ version: "1.97.10", git_commit: MATCHING_COMMIT, started_at: workerStartedAt }),
      });
      const evalResult = evaluateDeploymentVersions(persistentWithNullPeer);
      expect(evalResult.status).toBe("mismatch");
      expect(evalResult.settling).toBe(false);
    }
  });
});
