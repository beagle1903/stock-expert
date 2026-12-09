import assert from "node:assert/strict";
import test from "node:test";

import {
  coverageBasketRows,
  coverageIsComplete,
  coverageMissingSessions,
  coverageReasonDetail,
  coverageReasonLabel,
  coverageSummaryItems,
  coverageWindowLabel,
} from "../src/data/sessionCoverageViewModel.mjs";

function coverage(overrides = {}) {
  return {
    asOf: "2026-06-02",
    start: "2026-05-22",
    summary: {
      missingSessions: 1,
      unreviewedBaskets: 1,
      pendingBaskets: 1,
      supersededBaskets: 1,
      nonSessionBaskets: 1,
      nonSessionSnapshots: 1,
    },
    missingSessions: ["2026-05-25", "2026-05-26"],
    unreviewedBaskets: [
      { snapshotId: 2, signalDate: "2026-05-23", targetTradeDate: "2026-05-25", reason: "non_session", newestSnapshotHasNoPicks: false, signalDateAlreadyReviewed: false },
      { snapshotId: 3, signalDate: "2026-05-26", targetTradeDate: "2026-06-01", reason: "unreviewed", newestSnapshotHasNoPicks: false, signalDateAlreadyReviewed: false },
      { snapshotId: 4, signalDate: "2026-06-01", targetTradeDate: "2026-06-02", reason: "superseded", newestSnapshotHasNoPicks: true, signalDateAlreadyReviewed: false },
      { snapshotId: 6, signalDate: "2026-06-02", targetTradeDate: "2026-06-03", reason: "pending", newestSnapshotHasNoPicks: false, signalDateAlreadyReviewed: false },
    ],
    nonSessionSnapshots: [{ snapshotId: 5, snapshotDate: "2026-05-30" }],
    calendarWarnings: [],
    ...overrides,
  };
}

test("summary items keep persisted counts and flag gaps that need attention", () => {
  const items = coverageSummaryItems(coverage());

  assert.deepEqual(items.map((item) => [item.key, item.value, item.attention]), [
    ["missingSessions", 1, true],
    ["unreviewedBaskets", 1, true],
    ["pendingBaskets", 1, false],
    ["supersededBaskets", 1, false],
    ["nonSessionBaskets", 1, false],
    ["nonSessionSnapshots", 1, true],
  ]);
  assert.deepEqual(coverageSummaryItems(null), []);
});

test("basket rows keep signal date and target trade date distinct, newest first", () => {
  const rows = coverageBasketRows(coverage());

  assert.deepEqual(rows.map((row) => row.snapshotId), [6, 4, 3, 2]);
  assert.equal(rows[2].signalDate, "2026-05-26");
  assert.equal(rows[2].targetTradeDate, "2026-06-01");
  assert.deepEqual(
    rows.map((row) => row.reasonLabel),
    ["Pending review", "Superseded", "Unreviewed", "Non-session date"],
  );
  assert.match(rows[0].reasonDetail, /not reviewable yet/);
  assert.match(rows[1].reasonDetail, /newest snapshot for this signal date has no picks/);
  assert.match(rows[3].reasonDetail, /weekend or holiday/);
  assert.deepEqual(coverageBasketRows(null), []);
});

test("superseded detail depends on whether the newest snapshot owns picks", () => {
  assert.match(coverageReasonDetail("superseded"), /review reads that one/);
  assert.match(coverageReasonDetail("superseded", true), /has no picks/);
  assert.doesNotMatch(coverageReasonDetail("pending", true), /has no picks/);
});

test("superseded detail explains a signal date already reviewed from another snapshot", () => {
  assert.match(coverageReasonDetail("superseded", false, true), /already reviewed from another snapshot/);
  assert.match(coverageReasonDetail("superseded", true, true), /already reviewed from another snapshot/);
  assert.doesNotMatch(coverageReasonDetail("pending", false, true), /already reviewed/);

  const rows = coverageBasketRows(coverage({
    unreviewedBaskets: [
      { snapshotId: 7, signalDate: "2026-06-01", targetTradeDate: "2026-06-02", reason: "superseded", newestSnapshotHasNoPicks: false, signalDateAlreadyReviewed: true },
    ],
  }));
  assert.equal(rows[0].reasonLabel, "Superseded");
  assert.match(rows[0].reasonDetail, /signal date was already reviewed from another snapshot/);
});

test("reason labels fall back to the raw reason", () => {
  assert.equal(coverageReasonLabel("unreviewed"), "Unreviewed");
  assert.equal(coverageReasonLabel("other"), "other");
  assert.equal(coverageReasonDetail("other"), "");
});

test("missing sessions list newest first without mutating the payload", () => {
  const payload = coverage();

  assert.deepEqual(coverageMissingSessions(payload), ["2026-05-26", "2026-05-25"]);
  assert.deepEqual(payload.missingSessions, ["2026-05-25", "2026-05-26"]);
});

test("window label explains an empty database", () => {
  assert.equal(coverageWindowLabel(coverage()), "2026-05-22 → 2026-06-02");
  assert.equal(
    coverageWindowLabel(coverage({ start: null })),
    "No operational snapshots on or before 2026-06-02.",
  );
});

test("coverage is complete only without missing sessions, unreviewed baskets, or non-session snapshots", () => {
  assert.equal(coverageIsComplete(coverage()), false);
  assert.equal(
    coverageIsComplete(coverage({
      summary: {
        missingSessions: 0,
        unreviewedBaskets: 0,
        pendingBaskets: 2,
        supersededBaskets: 1,
        nonSessionBaskets: 0,
        nonSessionSnapshots: 0,
      },
    })),
    true,
  );
  assert.equal(coverageIsComplete(null), false);
});
