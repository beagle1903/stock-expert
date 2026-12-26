import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_STOCK_EXPERT_API_PORT,
  DEFAULT_STOCK_EXPERT_UI_PORT,
  resolveStockExpertApiPort,
  resolveStockExpertUiPort,
} from "../config/local-api.mjs";

test("uses the safe local API default", () => {
  assert.equal(DEFAULT_STOCK_EXPERT_API_PORT, 18765);
  assert.equal(resolveStockExpertApiPort({}), "18765");
});

test("accepts a valid API port override", () => {
  assert.equal(resolveStockExpertApiPort({ STOCK_EXPERT_API_PORT: " 19001 " }), "19001");
});

test("rejects invalid API port overrides", () => {
  for (const value of ["abc", "0", "65536", "18.5"]) {
    assert.throws(
      () => resolveStockExpertApiPort({ STOCK_EXPERT_API_PORT: value }),
      /integer between 1 and 65535/,
    );
  }
});

test("resolves the UI port with the same rules", () => {
  assert.equal(DEFAULT_STOCK_EXPERT_UI_PORT, 5173);
  assert.equal(resolveStockExpertUiPort({}), "5173");
  assert.equal(resolveStockExpertUiPort({ STOCK_EXPERT_UI_PORT: " 5180 " }), "5180");
  assert.throws(
    () => resolveStockExpertUiPort({ STOCK_EXPERT_UI_PORT: "abc" }),
    /STOCK_EXPERT_UI_PORT must be an integer between 1 and 65535/,
  );
});
