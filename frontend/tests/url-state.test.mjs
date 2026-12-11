import assert from "node:assert/strict";
import test from "node:test";

import {
  consoleSearch,
  idFromSearch,
  linkedSelectionFromSearch,
  missingLinkedReviewNotice,
  missingLinkedSnapshotNotice,
  resolveLinkedSelection,
  viewFromSearch,
} from "../src/data/urlStateViewModel.mjs";

const viewKeys = ["overview", "picks", "reviews", "snapshots", "diagnostics", "llm", "runs"];

test("reads a known view and falls back to picks", () => {
  assert.equal(viewFromSearch("?view=reviews", viewKeys), "reviews");
  assert.equal(viewFromSearch("?view=unknown", viewKeys), "picks");
  assert.equal(viewFromSearch("", viewKeys), "picks");
});

test("accepts only positive integer ids", () => {
  assert.equal(idFromSearch("?review=42", "review"), 42);
  for (const raw of ["0", "-3", "4.5", "1e3", "abc", "", " 7", "99999999999999999999"]) {
    assert.equal(idFromSearch(`?review=${encodeURIComponent(raw)}`, "review"), null, raw);
  }
  assert.equal(idFromSearch("?view=reviews", "review"), null);
});

test("reads review and snapshot selections from the URL", () => {
  assert.deepEqual(
    linkedSelectionFromSearch("?view=snapshots&snapshot=176&review=136"),
    { reviewId: 136, snapshotId: 176 },
  );
});

test("writes the selection only for the view that shows it", () => {
  assert.equal(consoleSearch("", { view: "reviews", reviewId: 136, snapshotId: 176 }), "?view=reviews&review=136");
  assert.equal(consoleSearch("", { view: "snapshots", reviewId: 136, snapshotId: 176 }), "?view=snapshots&snapshot=176");
  assert.equal(consoleSearch("?view=reviews&review=136", { view: "overview", reviewId: 136 }), "?view=overview");
  assert.equal(consoleSearch("?view=snapshots&snapshot=9", { view: "picks", snapshotId: 9 }), "");
  assert.equal(consoleSearch("?view=reviews", { view: "reviews", reviewId: null }), "?view=reviews");
});

test("round-trips a written URL back to the same selection", () => {
  const search = consoleSearch("", { view: "reviews", reviewId: 89 });
  assert.equal(viewFromSearch(search, viewKeys), "reviews");
  assert.equal(linkedSelectionFromSearch(search).reviewId, 89);
});

test("keeps unrelated query parameters", () => {
  assert.equal(
    consoleSearch("?debug=1&review=4", { view: "reviews", reviewId: 5 }),
    "?debug=1&review=5&view=reviews",
  );
});

test("restores a linked id that is in the persisted list", () => {
  assert.deepEqual(resolveLinkedSelection(89, [136, 89, 18], 136), { selectedId: 89, missingRequestedId: null });
});

test("falls back to the newest row and reports a missing linked id", () => {
  assert.deepEqual(resolveLinkedSelection(7, [136, 89], 136), { selectedId: 136, missingRequestedId: 7 });
  assert.deepEqual(resolveLinkedSelection(null, [136, 89], 136), { selectedId: 136, missingRequestedId: null });
  assert.deepEqual(resolveLinkedSelection(7, [], null), { selectedId: null, missingRequestedId: 7 });
});

test("names the missing linked row in its notice", () => {
  assert.match(missingLinkedReviewNotice(7), /Review #7 .*not in the persisted review history/);
  assert.match(missingLinkedSnapshotNotice(9), /Snapshot #9 .*not a published snapshot/);
});
