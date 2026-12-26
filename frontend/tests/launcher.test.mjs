import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";

import { servedByContainer } from "../scripts/dev.mjs";

async function withUi(status, body, check) {
  const server = http.createServer((_request, response) => {
    response.writeHead(status, { "Content-Type": "application/json" });
    response.end(body);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    await check(`http://127.0.0.1:${server.address().port}`);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

test("a healthy proxy without a host API is the Docker console", async () => {
  await withUi(200, '{"ok":true}', async (uiUrl) => {
    assert.equal(await servedByContainer(uiUrl, false), true);
    assert.equal(await servedByContainer(uiUrl, true), false);
  });
});

test("a host UI whose API is down can still be completed by the launcher", async () => {
  await withUi(500, "", async (uiUrl) => {
    assert.equal(await servedByContainer(uiUrl, false), false);
  });
});
