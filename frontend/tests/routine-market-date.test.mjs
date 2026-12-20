import assert from "node:assert/strict";
import test from "node:test";

import { marketDateSummary } from "../src/data/routineViewModel.mjs";

function marketDate(overrides = {}) {
  return {
    status: "match",
    date: "2026-12-18",
    modalRowCount: 635,
    datedRowCount: 662,
    staleRowCount: 13,
    zamanMissingCount: 0,
    ...overrides,
  };
}

test("a matching market date shows the stale rows the import excludes", () => {
  assert.deepEqual(marketDateSummary(marketDate()), {
    status: "match",
    date: "2026-12-18",
    label: null,
    detail: "Matches signal · 13 stale rows excluded",
    attention: false,
  });
  assert.equal(marketDateSummary(marketDate({ staleRowCount: 1 })).detail, "Matches signal · 1 stale row excluded");
  assert.equal(marketDateSummary(marketDate({ staleRowCount: 0 })).detail, "Matches signal");
});

test("a mismatched market date needs attention", () => {
  const summary = marketDateSummary(marketDate({ status: "mismatch", date: "2026-12-19" }));
  assert.equal(summary.date, "2026-12-19");
  assert.equal(summary.detail, "Differs from signal date");
  assert.equal(summary.attention, true);
});

test("missing Zaman values or an older API read as not verified", () => {
  for (const value of [marketDate({ status: "unavailable", date: null }), undefined, null]) {
    const summary = marketDateSummary(value);
    assert.equal(summary.date, null);
    assert.equal(summary.label, "Not verified");
    assert.equal(summary.attention, true);
  }
  assert.equal(marketDateSummary(marketDate({ status: "unreadable", date: null })).detail, "fiyat.csv could not be read");
});
