import assert from "node:assert/strict";
import test from "node:test";

import {
  appContentMode,
  createLatestRequestGuard,
  evidenceDisplayState,
  evidenceWindowOptions,
  factorCoverageLabel,
  factorIcStrength,
  findEvidencePattern,
  beatingUniverseLabel,
  findStrategySummary,
  guardrailDisplay,
  universeBenchmarkNotice,
  windowSessionLabel,
} from "../src/data/strategyEvidenceViewModel.mjs";

function sessionSpan(missingSessions = []) {
  return {
    startDate: "2026-11-02",
    endDate: "2026-11-30",
    sessionCount: 21,
    missingSessionCount: missingSessions.length,
    missingSessions,
  };
}

function fixture(overrides = {}) {
  return {
    status: "available",
    window: {
      requested: "10",
      availableReviewCount: 10,
      includedReviewCount: 10,
      startReviewDate: "2026-11-03",
      endReviewDate: "2026-11-30",
      sessionSpan: sessionSpan(),
    },
    comparison: {
      status: "available",
      strategies: [
        { strategy: "score_ranked", compoundedReturn: 0.01 },
        { strategy: "bucketed", compoundedReturn: 0.02 },
      ],
    },
    candidateEvidence: {
      status: "available",
      patterns: [
        { pattern: "setup_penalized", count: 4, averageReturn: -0.01, winRate: 0.25 },
      ],
    },
    breadth: { status: "available" },
    ...overrides,
  };
}

test("exposes only supported review windows", () => {
  assert.deepEqual(evidenceWindowOptions, ["5", "10", "20", "all"]);
});

test("accepts results only from the latest evidence request", () => {
  const guard = createLatestRequestGuard();
  const firstRequest = guard.begin();
  const secondRequest = guard.begin();

  assert.equal(guard.isLatest(firstRequest), false);
  assert.equal(guard.isLatest(secondRequest), true);
  guard.invalidate();
  assert.equal(guard.isLatest(secondRequest), false);
});

test("routes Strategy Lab independently of dashboard data", () => {
  assert.equal(appContentMode("diagnostics", false), "strategy_lab");
  assert.equal(appContentMode("snapshots", false), "snapshot_history");
  assert.equal(appContentMode("picks", false), "dashboard_unavailable");
  assert.equal(appContentMode("picks", true), "dashboard");
});

test("maps empty evidence to the explicit empty state", () => {
  assert.deepEqual(evidenceDisplayState({ status: "empty" }), {
    kind: "empty",
    notices: [],
  });
});

test("maps incomplete evidence to a partial state with scoped notices", () => {
  const state = evidenceDisplayState(fixture({
    comparison: { status: "partial", strategies: [] },
    candidateEvidence: { status: "partial", patterns: [] },
    breadth: { status: "unavailable" },
  }));

  assert.equal(state.kind, "partial");
  assert.equal(state.notices.length, 3);
  assert.match(state.notices[0], /excluded from the comparison/);
  assert.match(state.notices[1], /candidate outcomes/);
  assert.match(state.notices[2], /signal snapshot/);
});

test("maps complete evidence and resolves strategy and setup-penalty rows", () => {
  const evidence = fixture();

  assert.deepEqual(evidenceDisplayState(evidence), { kind: "complete", notices: [] });
  assert.equal(findStrategySummary(evidence, "bucketed").compoundedReturn, 0.02);
  assert.equal(findEvidencePattern(evidence, "setup_penalized").count, 4);
  assert.equal(findEvidencePattern(evidence, "missing"), null);
});

test("adds no degraded-evidence notice when no session in the window is missing", () => {
  const evidence = fixture();

  assert.deepEqual(evidenceDisplayState(evidence), { kind: "complete", notices: [] });
  assert.equal(windowSessionLabel(evidence), "0 missing sessions");
});

test("flags a single missing session first and marks the evidence partial", () => {
  const evidence = fixture({
    window: { ...fixture().window, sessionSpan: sessionSpan(["2026-11-16"]) },
    breadth: { status: "partial" },
  });
  const state = evidenceDisplayState(evidence);

  assert.equal(state.kind, "partial");
  assert.equal(state.notices.length, 2);
  assert.equal(
    state.notices[0],
    "Degraded evidence: 1 BIST session from signal date 2026-11-02 to review date 2026-11-30 "
      + "has no operational (daily CSV or legacy) snapshot (2026-11-16).",
  );
  assert.equal(windowSessionLabel(evidence), "1 missing session");
});

test("pluralizes missing sessions and truncates the listed dates after five", () => {
  const missing = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17"];
  const evidence = fixture({ window: { ...fixture().window, sessionSpan: sessionSpan(missing) } });
  const state = evidenceDisplayState(evidence);

  assert.equal(state.kind, "partial");
  assert.deepEqual(state.notices, [
    "Degraded evidence: 7 BIST sessions from signal date 2026-11-02 to review date 2026-11-30 "
      + "have no operational (daily CSV or legacy) snapshot "
      + "(2026-11-09, 2026-11-10, 2026-11-11, 2026-11-12, 2026-11-13, +2 more).",
  ]);
  assert.equal(windowSessionLabel(evidence), "7 missing sessions");
});

test("lists exactly five missing sessions without a remainder", () => {
  const missing = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13"];
  const state = evidenceDisplayState(fixture({ window: { ...fixture().window, sessionSpan: sessionSpan(missing) } }));

  assert.match(state.notices[0], /\(2026-11-09, 2026-11-10, 2026-11-11, 2026-11-12, 2026-11-13\)\.$/);
});

test("adds no session notice when an available payload has no session span", () => {
  for (const sessionSpan of [null, undefined]) {
    const state = evidenceDisplayState(fixture({ window: { ...fixture().window, sessionSpan } }));
    assert.equal(state.kind, "complete");
    assert.deepEqual(state.notices, []);
  }
});

test("has no session label without a session span", () => {
  assert.equal(windowSessionLabel(null), null);
  assert.equal(windowSessionLabel({ status: "empty", window: { sessionSpan: null } }), null);
});

function guardrail(overrides = {}) {
  return {
    status: "insufficient_data",
    pilotStatus: "promoted",
    sessionTarget: 20,
    minimumMeanExcessReturn: 0,
    sessionCount: 4,
    meanExcessReturn: 0.0123,
    sessionsBeatingUniverse: 3,
    startReviewDate: "2026-12-01",
    endReviewDate: "2026-12-04",
    ...overrides,
  };
}

test("universe benchmark notice explains not-captured legacy reviews", () => {
  assert.equal(universeBenchmarkNotice({ status: "captured" }), null);
  assert.equal(universeBenchmarkNotice(undefined), null);
  assert.match(
    universeBenchmarkNotice({ status: "not_captured", capturedSessionCount: 0, notCapturedSessionCount: 10 }),
    /not captured and are never recomputed/,
  );
  assert.equal(
    universeBenchmarkNotice({ status: "partial", capturedSessionCount: 3, notCapturedSessionCount: 7 }),
    "7 reviews in this window predate the universe benchmark (not captured); excess return covers the 3 captured sessions only.",
  );
  const state = evidenceDisplayState(fixture({
    universeBenchmark: { status: "partial", capturedSessionCount: 1, notCapturedSessionCount: 1 },
  }));
  assert.equal(state.kind, "partial");
  assert.match(state.notices.join(" "), /1 review in this window predates the universe benchmark/);
});

test("guardrail display separates insufficient data from pass and flag", () => {
  const insufficient = guardrailDisplay(guardrail());
  assert.equal(insufficient.tone, "pending");
  assert.equal(insufficient.title, "Insufficient data");
  assert.match(insufficient.detail, /4 of 20 captured bucketed sessions \(mean excess \+1\.23%\)/);
  assert.match(insufficient.detail, /never switches strategy/);

  const passed = guardrailDisplay(guardrail({ status: "pass", sessionCount: 20 }));
  assert.equal(passed.tone, "pass");
  assert.match(passed.detail, /at or above the 0\.00% threshold \(review dates 2026-12-01 to 2026-12-04\)/);

  const flagged = guardrailDisplay(guardrail({ status: "flag", sessionCount: 20, meanExcessReturn: -0.004 }));
  assert.equal(flagged.tone, "flag");
  assert.equal(flagged.title, "Flagged");
  assert.match(flagged.detail, /-0\.40% excess/);

  const notApplicable = guardrailDisplay(guardrail({ status: "not_applicable", pilotStatus: "rolled_back" }));
  assert.equal(notApplicable.title, "Not applicable");
  assert.match(notApplicable.detail, /pilot is rolled back/);
  assert.equal(guardrailDisplay(null).tone, "pending");
});

test("sessions beating universe never shows not_captured as zero", () => {
  assert.equal(beatingUniverseLabel({ capturedSessionCount: 0, notCapturedSessionCount: 10, sessionsBeatingUniverse: 0 }), "—");
  assert.equal(beatingUniverseLabel(undefined), "—");
  assert.equal(beatingUniverseLabel({ capturedSessionCount: 5, notCapturedSessionCount: 0, sessionsBeatingUniverse: 3 }), "3/5");
  assert.equal(beatingUniverseLabel({ capturedSessionCount: 3, notCapturedSessionCount: 7, sessionsBeatingUniverse: 2 }), "2/3 captured");
});

function factorEvidence(overrides = {}) {
  return {
    status: "available",
    sessionCount: 8,
    skippedSessionCount: 2,
    minimumCandidatesPerSession: 10,
    candidateCount: 400,
    hitRateTopN: 5,
    baseWinRate: 0.1,
    fields: [],
    note: "Descriptive evidence over reviewed top-50 candidates, not a forecast.",
    ...overrides,
  };
}

test("labels factor coverage with counted and skipped sessions", () => {
  assert.equal(
    factorCoverageLabel(factorEvidence()),
    "8 sessions with 10+ candidates · 400 candidates · 2 skipped (under 10 candidates)",
  );
  assert.equal(
    factorCoverageLabel(factorEvidence({ sessionCount: 1, skippedSessionCount: 0, candidateCount: 50 })),
    "1 session with 10+ candidates · 50 candidates",
  );
  assert.equal(factorCoverageLabel(undefined), "Factor evidence not reported");
});

test("marks only |t| >= 2 as notable and missing t as undefined", () => {
  assert.equal(factorIcStrength({ tStat: 2.4 }), "notable");
  assert.equal(factorIcStrength({ tStat: -2 }), "notable");
  assert.equal(factorIcStrength({ tStat: 1.99 }), "noise");
  assert.equal(factorIcStrength({ tStat: null }), "undefined");
});

test("adds a factor notice only when no window session meets the candidate minimum", () => {
  assert.deepEqual(evidenceDisplayState(fixture({ factorEvidence: factorEvidence() })), { kind: "complete", notices: [] });
  const state = evidenceDisplayState(fixture({ factorEvidence: factorEvidence({ status: "unavailable", sessionCount: 0 }) }));
  assert.equal(state.kind, "partial");
  assert.match(state.notices[0], /at least 10 stored candidates/);
});
