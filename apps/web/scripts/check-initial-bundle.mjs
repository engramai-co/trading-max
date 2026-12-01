import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile } from "node:fs/promises";
import { createInterface } from "node:readline";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

function chunkPath(path) {
  return path.replaceAll("\\", "/").match(/(?:^|\/)(static\/chunks\/[^/]+\.js)$/)?.[1];
}

function isForbiddenModule(identity) {
  return /(?:^|\/)node_modules\/(?:@radix-ui\/|radix-ui\/|cmdk\/)/.test(identity.replaceAll("\\", "/"));
}

export async function initialBundleViolations(routes, records) {
  const initialByRoute = new Map(routes.map(route => [route, new Set()]));
  const exactChunks = new Set();
  const forbiddenByChunk = new Map();
  function rememberForbidden(chunk, identities) {
    for (const identity of identities.filter(isForbiddenModule)) {
      if (!forbiddenByChunk.has(chunk)) forbiddenByChunk.set(chunk, new Set());
      forbiddenByChunk.get(chunk).add(identity);
    }
  }
  for await (const record of records) {
    const initial = initialByRoute.get(record.route);
    if (!initial) continue;
    if (record.type === "group" && (record.kind === "bootstrap" || record.kind === "render_dependent")) {
      for (const output of record.outputs) {
        const chunk = chunkPath(output);
        if (chunk) initial.add(chunk);
      }
    } else if (record.type === "output" && record.coverage === "exact") {
      const chunk = chunkPath(record.filename);
      if (!chunk) continue;
      exactChunks.add(chunk);
      rememberForbidden(chunk, record.modules);
    } else if (record.type === "part") {
      // Parts also name sources folded into another module by Turbopack.
      const chunk = chunkPath(record.filename);
      if (chunk) rememberForbidden(chunk, [record.source_path]);
    }
  }
  return Array.from(initialByRoute, ([route, chunks]) => {
    if (!chunks.size) return [`${route}: missing initial client chunk groups`];
    return Array.from(chunks).flatMap(chunk => {
      if (!exactChunks.has(chunk)) {
        // The Turbopack bootstrap is generated directly and has no module list.
        return chunk.startsWith("static/chunks/turbopack-") ? [] : [`${route}: missing module coverage for ${chunk}`];
      }
      return Array.from(forbiddenByChunk.get(chunk) ?? [], module => `${route}: ${module} in ${chunk}`);
    });
  }).flat();
}

async function* analyzerRecords(stream) {
  for await (const line of createInterface({ input: stream })) yield JSON.parse(line);
}

async function main() {
  const webRoot = fileURLToPath(new URL("../", import.meta.url));
  const routes = JSON.parse(await readFile(resolve(webRoot, ".next/diagnostics/route-bundle-stats.json"), "utf8"));
  if (!routes.length) throw new Error("The production bundle manifest has no routes.");
  const nextCli = fileURLToPath(import.meta.resolve("next/dist/bin/next"));
  const analyzer = spawn(process.execPath, [nextCli, "analyze", "export"], {
    cwd: webRoot, stdio: ["ignore", "pipe", "inherit"],
  });
  const exited = once(analyzer, "close");
  // The analyzer uses its own chunk names. Join its initial groups to its
  // module membership and use the production route list to verify coverage.
  const violations = await initialBundleViolations(routes.map(({ route }) => route), analyzerRecords(analyzer.stdout));
  const [code] = await exited;
  if (code !== 0) throw new Error("Could not export the Turbopack bundle. Run npm run build -- --analyze first.");
  if (violations.length) throw new Error(`Initial JavaScript bundle check failed:\n${violations.join("\n")}`);
  console.log(`Checked initial JavaScript modules for ${routes.length} routes.`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await main();
}
