import assert from "node:assert/strict";
import http from "node:http";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createServer, loadConfigFromFile, resolveConfig } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const environmentKeys = ["STOCK_EXPERT_API_PORT", "STOCK_EXPERT_UI_PORT"];
const originalEnvironment = Object.fromEntries(environmentKeys.map((key) => [key, process.env[key]]));

function setEnvironment(values) {
  for (const key of environmentKeys) {
    if (values[key] === undefined) delete process.env[key];
    else process.env[key] = values[key];
  }
}

const listen = (server) => new Promise((resolve) => {
  server.listen(0, "127.0.0.1", () => resolve(server.address().port));
});
const close = (server) => new Promise((resolve) => { server.close(resolve); });

let api;
let apiPort;

before(async () => {
  api = http.createServer((request, response) => {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ host: request.headers.host, origin: request.headers.origin ?? null }));
  });
  apiPort = await listen(api);
});

after(async () => {
  setEnvironment(originalEnvironment);
  await close(api);
});

test("dev and preview servers bind to loopback on the fixed UI port", async () => {
  setEnvironment({});
  const config = await resolveConfig({ root, logLevel: "silent" }, "serve");
  for (const [name, options] of Object.entries({ server: config.server, preview: config.preview })) {
    assert.equal(options.host, "127.0.0.1", name);
    assert.equal(options.port, 5173, name);
    assert.equal(options.strictPort, true, name);
    assert.equal(options.cors, false, name);
    assert.deepEqual(options.allowedHosts, [], name);
    assert.equal(options.proxy["/api"].target, "http://127.0.0.1:18765", name);
    assert.equal(options.proxy["/api"].changeOrigin, false, name);
  }
});

test("the proxy forwards the browser's Host and Origin unchanged on custom ports", async () => {
  const probe = http.createServer();
  const uiPort = await listen(probe);
  await close(probe);
  setEnvironment({ STOCK_EXPERT_API_PORT: String(apiPort), STOCK_EXPERT_UI_PORT: String(uiPort) });
  const { config } = await loadConfigFromFile({ command: "serve", mode: "development" }, undefined, root);
  // Merged here because Vite ignores an inline `watch: null` over a config file,
  // and the leftover file watchers would keep the test process alive.
  const server = await createServer({
    ...config,
    root,
    configFile: false,
    logLevel: "silent",
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { ...config.server, warmup: undefined, hmr: false, watch: null },
  });
  try {
    await server.listen();
    assert.equal(server.httpServer.address().address, "127.0.0.1");
    assert.equal(server.httpServer.address().port, uiPort);
    const origin = `http://127.0.0.1:${uiPort}`;
    const response = await fetch(`${origin}/api/routine`, { method: "POST", headers: { Origin: origin }, body: "{}" });
    assert.deepEqual(await response.json(), { host: `127.0.0.1:${uiPort}`, origin });
    const crossOrigin = await fetch(`${origin}/api/health`, { headers: { Origin: "http://localhost:3000" } });
    assert.equal(crossOrigin.headers.get("access-control-allow-origin"), null);
  } finally {
    await server.close();
  }
});
