"use strict";

const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

function loadPolicyModule() {
  const packaged = path.join(__dirname, "web-entry-policy.mjs");
  if (fs.existsSync(packaged)) {
    return require(packaged);
  }
  return require(path.resolve(__dirname, "../../apps/web/lib/web-entry-policy.mjs"));
}

const {
  DUPLICATE_HEADER,
  evaluateHostRequest,
  resolveHostPolicy,
} = loadPolicyModule();

const REJECTED_HEADERS = {
  "Cache-Control": "private, no-store",
  Connection: "close",
  "Content-Type": "application/json",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
};

const loggedWarnings = new Set();

function warnOnce(message) {
  if (!message || loggedWarnings.has(message)) return;
  loggedWarnings.add(message);
  console.warn(message);
}

function extractRawHostHeader(rawHeaders, fallbackHeaders) {
  if (Array.isArray(rawHeaders)) {
    let found = null;
    for (let i = 0; i + 1 < rawHeaders.length; i += 2) {
      if (String(rawHeaders[i]).toLowerCase() !== "host") continue;
      if (found !== null) return DUPLICATE_HEADER;
      found = String(rawHeaders[i + 1]);
    }
    return found;
  }
  const host = fallbackHeaders && fallbackHeaders.host;
  if (Array.isArray(host)) return DUPLICATE_HEADER;
  return typeof host === "string" ? host : null;
}

function inspectRawHttpRequest(req, env = process.env, onWarning = warnOnce) {
  const policy = resolveHostPolicy(env);
  if (policy.warning) {
    onWarning(policy.warning);
  }
  const hostHeader = extractRawHostHeader(req.rawHeaders, req.headers);
  return evaluateHostRequest({
    method: req.method || "GET",
    rawUrl: req.url,
    hostHeader,
    policy,
  });
}

function wrapRequestListener(listener) {
  return function guardedRequestListener(req, res) {
    const decision = inspectRawHttpRequest(req);
    if (!decision.allowed) {
      req.resume();
      res.writeHead(decision.status, REJECTED_HEADERS);
      if ((req.method || "GET").toUpperCase() === "HEAD") {
        res.end();
      } else {
        res.end(
          JSON.stringify({
            detail: {
              code: decision.code,
              message: decision.message,
            },
          }),
        );
      }
      return;
    }
    if (decision.normalizedPath !== null) {
      req.url = decision.normalizedPath;
    }
    const forward = () => listener.call(this, req, res);
    if (!["POST", "PUT", "PATCH", "DELETE"].includes(req.method)) return forward();
    const limit = req.url.split("?", 1)[0] === "/api/browser-events" ? 512 : 1_000_000;
    const reject = () => {
      req.resume();
      res.writeHead(413, REJECTED_HEADERS);
      res.end(JSON.stringify({ detail: { code: "request_too_large" } }));
    };
    if (Number(req.headers["content-length"]) > limit) return reject();
    if (!req.headers["transfer-encoding"]) return forward();

    const chunks = [];
    let total = 0;
    function checkBody() {
      if (total + req.readableLength > limit) {
        req.off("readable", checkBody);
        return reject();
      }
      if (req.complete) {
        req.off("readable", checkBody);
        if (total) req.unshift(Buffer.concat(chunks, total));
        return forward();
      }
      const chunk = req.read();
      if (chunk) {
        total += chunk.length;
        chunks.push(chunk);
      }
    }
    req.on("readable", checkBody);
  };
}

function writeSocketRejection(socket, decision) {
  const body = JSON.stringify({
    detail: {
      code: decision.code,
      message: decision.message,
    },
  });
  socket.on("error", () => {});
  if (socket.destroyed || !socket.writable) return;
  socket.end(
    "HTTP/1.1 403 Forbidden\r\n" +
      "Cache-Control: private, no-store\r\n" +
      "Connection: close\r\n" +
      "Content-Type: application/json\r\n" +
      `Content-Length: ${Buffer.byteLength(body)}\r\n` +
      "X-Content-Type-Options: nosniff\r\n" +
      "X-Frame-Options: DENY\r\n\r\n" +
      body,
  );
}

const connectGuardedServers = new WeakSet();

function wrapServerUpgrade(server) {
  const originalEmit = server.emit;
  server.emit = function guardedEmit(event, ...args) {
    if (event === "upgrade") {
      const [req, socket] = args;
      const decision = inspectRawHttpRequest(req);
      if (!decision.allowed) {
        writeSocketRejection(socket, decision);
        return false;
      }
      if (decision.normalizedPath !== null) {
        req.url = decision.normalizedPath;
      }
    }
    return originalEmit.apply(this, [event, ...args]);
  };
  return server;
}

function wrapServerConnect(server) {
  if (connectGuardedServers.has(server)) {
    return server;
  }
  connectGuardedServers.add(server);
  server.on("connect", () => {});
  const originalEmit = server.emit;
  server.emit = function guardedConnectEmit(event, ...args) {
    if (event === "connect") {
      const [req, socket] = args;
      const decision = inspectRawHttpRequest({
        method: "CONNECT",
        url: req && req.url,
        rawHeaders: req && req.rawHeaders,
        headers: req && req.headers,
      });
      const rejection = decision.allowed
        ? {
            allowed: false,
            status: 403,
            code: "connect_not_allowed",
            message: "CONNECT requests are not allowed",
          }
        : decision;
      writeSocketRejection(socket, rejection);
      return true;
    }
    return originalEmit.apply(this, [event, ...args]);
  };
  return server;
}

let installed = false;

function installStandaloneHttpGuard() {
  const startupPolicy = resolveHostPolicy(process.env);
  if (startupPolicy.warning) {
    warnOnce(startupPolicy.warning);
  }
  if (installed) return;
  installed = true;
  const originalCreateServer = http.createServer;
  http.createServer = function guardedCreateServer(optionsOrListener, maybeListener) {
    let server;
    if (typeof optionsOrListener === "function") {
      server = originalCreateServer.call(this, wrapRequestListener(optionsOrListener));
    } else if (typeof maybeListener === "function") {
      server = originalCreateServer.call(
        this,
        optionsOrListener,
        wrapRequestListener(maybeListener),
      );
    } else {
      server = originalCreateServer.call(this, optionsOrListener, maybeListener);
    }
    return wrapServerConnect(wrapServerUpgrade(server));
  };
}

module.exports = {
  extractRawHostHeader,
  inspectRawHttpRequest,
  wrapRequestListener,
  wrapServerUpgrade,
  wrapServerConnect,
  installStandaloneHttpGuard,
};
