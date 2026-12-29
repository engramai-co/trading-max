import { cp, mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = process.cwd();
const deployLocalDir = path.dirname(fileURLToPath(import.meta.url));
const standaloneRoot = path.join(webRoot, ".next", "standalone");
const staticSource = path.join(webRoot, ".next", "static");
const staticTarget = path.join(standaloneRoot, ".next", "static");
const publicSource = path.join(webRoot, "public");
const publicTarget = path.join(standaloneRoot, "public");
const guardSource = path.join(deployLocalDir, "standalone-http-guard.cjs");
const guardTarget = path.join(standaloneRoot, "standalone-http-guard.cjs");
const policySource = path.join(webRoot, "lib", "web-entry-policy.mjs");
const policyTarget = path.join(standaloneRoot, "web-entry-policy.mjs");
const serverEntry = path.join(standaloneRoot, "server.js");

await mkdir(path.dirname(staticTarget), { recursive: true });
await cp(staticSource, staticTarget, { force: true, recursive: true });
await cp(publicSource, publicTarget, { force: true, recursive: true });
await cp(guardSource, guardTarget, { force: true });
await cp(path.join(deployLocalDir, "web-runtime.mjs"), path.join(standaloneRoot, "web-runtime.mjs"), {force: true});
await cp(policySource, policyTarget, { force: true });

const serverSource = await readFile(serverEntry, "utf8");
const guardSnippet = "require('./web-runtime.mjs').installWebRuntime()\nrequire('./standalone-http-guard.cjs').installStandaloneHttpGuard()\n";
const anchor = "const { startServer } = require('next/dist/server/lib/start-server')";
if (!serverSource.includes(guardSnippet)) {
  if (!serverSource.includes(anchor)) {
    throw new Error("Unsupported Next standalone entry; raw HTTP guard was not applied");
  }
  await writeFile(serverEntry, serverSource.replace(anchor, `${guardSnippet}${anchor}`), "utf8");
}
