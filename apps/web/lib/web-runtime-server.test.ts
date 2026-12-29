import { lstatSync, mkdtempSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

const runtimeModule = path.resolve(process.cwd(), "../../deploy/local/web-runtime.mjs");

describe("web runtime telemetry publisher", () => {
  const tempDirs: string[] = [];

  afterEach(() => {
    delete process.env.TRADING_MAX_WEB_CACHE_SCOPE;
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    vi.doUnmock("node:fs");
    vi.resetModules();
    for (const dir of tempDirs.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it.each([undefined, "0", "1"])("passes the legacy credential only before cutover (%s)", async flag => {
    vi.stubEnv("TRADING_MAX_STATE_ROOT", undefined);
    vi.stubEnv("TRADING_MAX_API_TOKEN", "synthetic-secret");
    vi.stubEnv("PORTFOLIO_BACKEND_TOKEN", "synthetic-secret");
    vi.stubEnv("TRADING_MAX_WEB_SESSIONS", flag);
    (await import(runtimeModule)).installWebRuntime();
    expect(process.env.TRADING_MAX_API_TOKEN).toBeUndefined();
    expect(process.env.PORTFOLIO_BACKEND_TOKEN).toBe(flag === "1" ? undefined : "synthetic-secret");
  });

  it("publishes running web metadata and marks stopped only for matching pid/startedAt", async () => {
    const root = mkdtempSync(path.join(os.tmpdir(), "tm-web-runtime-"));
    tempDirs.push(root);

    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "build-uuid-123",
      webBuildVersion: "1.97.10",
      webBuildCommit: "1111222233334444555566667777888899990000",
      webBuildTime: "2026-12-03T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    vi.stubEnv("TRADING_MAX_STATE_ROOT", root);

    const { startWebRuntimeTelemetry } = await import("./web-runtime-server");
    const signalSpy = vi.spyOn(process, "once");

    (await import(runtimeModule)).installWebRuntime();
    startWebRuntimeTelemetry();

    const filePath = path.join(root, "runtime", "web-runtime.json");
    const payload = JSON.parse(readFileSync(filePath, "utf8")) as Record<string, unknown>;
    expect(process.env.TRADING_MAX_STATE_ROOT).toBeUndefined();
    expect(process.env.TRADING_MAX_WEB_CACHE_SCOPE).toMatch(/^[a-f0-9]{64}$/);
    expect(payload.schema).toBe(1);
    expect(payload.status).toBe("running");
    expect(payload.pid).toBe(process.pid);
    expect(payload.version).toBe("1.97.10");
    expect(payload.git_commit).toBe("1111222233334444555566667777888899990000");
    expect(payload.build_time).toBe("2026-12-03T07:00:00Z");
    expect(payload.build_id).toBe("build-uuid-123");
    expect(payload.host_guard).toBe("ok");

    const sigtermHandler = signalSpy.mock.calls.find(([event]) => event === "SIGTERM")?.[1] as
      | (() => void)
      | undefined;
    expect(typeof sigtermHandler).toBe("function");

    writeFileSync(
      filePath,
      JSON.stringify({ ...payload, pid: process.pid + 100, started_at: "2099-01-01T00:00:00Z" }),
      "utf8",
    );
    sigtermHandler?.();
    const preserved = JSON.parse(readFileSync(filePath, "utf8")) as Record<string, unknown>;
    expect(preserved.status).toBe("running");
    expect(preserved.pid).toBe(process.pid + 100);
    signalSpy.mockRestore();

    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "build-uuid-123",
      webBuildVersion: "1.97.10",
      webBuildCommit: "1111222233334444555566667777888899990000",
      webBuildTime: "2026-12-03T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    const { startWebRuntimeTelemetry: startAgain } = await import("./web-runtime-server");
    const signalSpy2 = vi.spyOn(process, "once");
    vi.stubEnv("TRADING_MAX_STATE_ROOT", root);
    (await import(runtimeModule)).installWebRuntime();
    startAgain();
    const sigtermHandler2 = signalSpy2.mock.calls.find(([event]) => event === "SIGTERM")?.[1] as
      | (() => void)
      | undefined;
    sigtermHandler2?.();
    const stoppedPayload = JSON.parse(readFileSync(filePath, "utf8")) as Record<string, unknown>;
    expect(stoppedPayload.status).toBe("stopped");
    signalSpy2.mockRestore();
  });

  it.each([["ENOENT", 0], ["EACCES", 1]] as const)("contains publish and cleanup failures (%s)", async (code, warnings) => {
    const root = mkdtempSync(path.join(os.tmpdir(), "tm-web-cleanup-"));
    tempDirs.push(root);
    vi.stubEnv("TRADING_MAX_STATE_ROOT", root);
    vi.doMock("./health-server", () => ({ webComponentRuntimeStatus: () => ({}) }));
    const unlink = vi.fn(() => { throw Object.assign(new Error(), { code }); });
    vi.doMock("node:fs", async (original) => ({
      ...await original<typeof import("node:fs")>(),
      renameSync: () => { throw new Error("publish failed"); },
      unlinkSync: unlink,
    }));
    const { startWebRuntimeTelemetry } = await import("./web-runtime-server");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.useFakeTimers();
    try {
      (await import(runtimeModule)).installWebRuntime();
      startWebRuntimeTelemetry();
      vi.advanceTimersByTime(30_000);
      expect(unlink).toHaveBeenCalledTimes(2);
      expect(warn).toHaveBeenCalledTimes(warnings);
      if (warnings) expect(warn).toHaveBeenCalledWith(expect.stringContaining(".pending-web-"));
    } finally {
      vi.useRealTimers();
      vi.doUnmock("./health-server");
    }
  });

  it("refuses symlink runtime targets", async () => {
    const root = mkdtempSync(path.join(os.tmpdir(), "tm-web-symlink-"));
    tempDirs.push(root);
    const outside = path.join(root, "outside.json");
    writeFileSync(outside, '{"untouched":true}', "utf8");
    const runtimeDir = path.join(root, "runtime");
    mkdirSync(runtimeDir, { recursive: true });
    symlinkSync(outside, path.join(runtimeDir, "web-runtime.json"));

    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "build-uuid-123",
      webBuildVersion: "1.97.10",
      webBuildCommit: "1111222233334444555566667777888899990000",
      webBuildTime: "2026-12-03T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    vi.stubEnv("TRADING_MAX_STATE_ROOT", root);

    const { startWebRuntimeTelemetry } = await import("./web-runtime-server");
    (await import(runtimeModule)).installWebRuntime();
    startWebRuntimeTelemetry();

    expect(lstatSync(path.join(runtimeDir, "web-runtime.json")).isSymbolicLink()).toBe(true);
    expect(readFileSync(outside, "utf8")).toBe('{"untouched":true}');
  });

  it("publishes degraded host_guard when personal_tailnet fails open and ok once recovered", async () => {
    const root = mkdtempSync(path.join(os.tmpdir(), "tm-web-guard-"));
    tempDirs.push(root);
    const filePath = path.join(root, "runtime", "web-runtime.json");

    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "build-uuid-123",
      webBuildVersion: "1.97.86",
      webBuildCommit: "1111222233334444555566667777888899990000",
      webBuildTime: "2026-12-15T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    vi.stubEnv("TRADING_MAX_STATE_ROOT", root);
    vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
    vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "tailscale BackendState is Starting");

    const { startWebRuntimeTelemetry } = await import("./web-runtime-server");
    (await import(runtimeModule)).installWebRuntime();
    startWebRuntimeTelemetry();

    const degradedPayload = JSON.parse(readFileSync(filePath, "utf8")) as Record<string, unknown>;
    expect(degradedPayload.host_guard).toBe("degraded");

    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "build-uuid-123",
      webBuildVersion: "1.97.86",
      webBuildCommit: "1111222233334444555566667777888899990000",
      webBuildTime: "2026-12-15T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "");
    vi.stubEnv(
      "TRADING_MAX_TAILNET_HOSTS",
      "mac-mini.example.net,100.64.0.10,fd7a:115c:a1e0::10",
    );

    const { startWebRuntimeTelemetry: startRecovered } = await import("./web-runtime-server");
    vi.stubEnv("TRADING_MAX_STATE_ROOT", root);
    (await import(runtimeModule)).installWebRuntime();
    startRecovered();

    const okPayload = JSON.parse(readFileSync(filePath, "utf8")) as Record<string, unknown>;
    expect(okPayload.host_guard).toBe("ok");
  });
});
