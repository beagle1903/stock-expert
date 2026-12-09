import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { appContentMode } from "../src/data/strategyEvidenceViewModel.mjs";
import {
  LLM_DETAIL_FIRST_QUERY,
  LLM_PICK_CAPTION,
  LLM_SHADOW_NOTICE,
  armReturnLabel,
  formatCost,
  formatLatency,
  formatTokens,
  llmPilotDisplayState,
  llmRunNotices,
  pairStatusLabel,
  pairStatusTone,
  pairedEvidenceDisplay,
  pickReturnLabel,
  pilotOptionLabel,
  resolveSelectedRunId,
  runDetailForSelection,
  runStatusLabel,
  runStatusTone,
  signedPercent,
  valueTone,
  wonLabel,
} from "../src/data/llmPilotViewModel.mjs";

function payload(overrides = {}) {
  return {
    pilots: [{
      name: "llm-rerank:test/model-a:free:rerank-v1",
      modelId: "test/model-a:free",
      promptVersion: "rerank-v1",
      status: "active",
      startedSignalDate: "2026-11-18",
      isConfigured: true,
    }],
    selectedPilot: "llm-rerank:test/model-a:free:rerank-v1",
    evidence: null,
    sessions: [],
    sessionLimit: 60,
    totalSessions: 0,
    ...overrides,
  };
}

function detail(overrides = {}) {
  return {
    runId: 7,
    status: "ok",
    reusedFromRunId: null,
    reviewDate: "2026-11-19",
    errorMessage: null,
    ...overrides,
  };
}

test("routes the LLM Pilot view independently of latest picks", () => {
  assert.equal(appContentMode("llm", false), "llm_pilot");
  assert.equal(appContentMode("llm", true), "llm_pilot");
  assert.equal(appContentMode("picks", false), "dashboard_unavailable");
});

test("separates loading, error, empty, and ready states", () => {
  assert.equal(llmPilotDisplayState("loading", null), "loading");
  assert.equal(llmPilotDisplayState("idle", null), "loading");
  assert.equal(llmPilotDisplayState("error", null), "error");
  assert.equal(llmPilotDisplayState("error", payload()), "error");
  assert.equal(llmPilotDisplayState("loaded", payload({ pilots: [], selectedPilot: null })), "empty");
  assert.equal(llmPilotDisplayState("loaded", payload()), "ready");
  // A background reload keeps the loaded evidence on screen.
  assert.equal(llmPilotDisplayState("loading", payload()), "ready");
});

test("labels pair and run statuses with semantic tones", () => {
  assert.equal(pairStatusLabel("awaiting_review"), "Awaiting review");
  assert.equal(pairStatusLabel("complete"), "Complete pair");
  assert.equal(pairStatusLabel("incomplete"), "Incomplete pair");
  assert.equal(pairStatusLabel("unpaired"), "Unpaired");
  assert.deepEqual(
    ["awaiting_review", "complete", "incomplete", "unpaired"].map(pairStatusTone),
    ["pending", "complete", "incomplete", "unpaired"],
  );
  assert.equal(runStatusLabel("ok"), "Valid answer");
  assert.equal(runStatusLabel("invalid"), "Invalid answer");
  assert.equal(runStatusLabel("error"), "Call error");
  assert.deepEqual(["ok", "invalid", "error"].map(runStatusTone), ["complete", "incomplete", "failed"]);
});

test("formats signed percentages and the edge sign", () => {
  assert.equal(signedPercent(0.0123), "+1.23%");
  assert.equal(signedPercent(-0.005), "-0.50%");
  assert.equal(signedPercent(0), "0.00%");
  assert.equal(signedPercent(-0.00001), "0.00%");
  assert.equal(signedPercent(null), "—");
  assert.equal(valueTone(0.01), "positive");
  assert.equal(valueTone(-0.01), "negative");
  assert.equal(valueTone(0), "neutral");
  assert.equal(valueTone(null), "neutral");
});

test("summarizes arm returns without inventing values", () => {
  assert.equal(armReturnLabel(null), "No basket");
  assert.equal(armReturnLabel({ pickCount: 3, evaluatedCount: 0, wins: 0, avgReturn: null, isComplete: false }), "Pending");
  assert.equal(armReturnLabel({ pickCount: 3, evaluatedCount: 3, wins: 2, avgReturn: 0.02, isComplete: true }), "+2.00%");
  assert.equal(wonLabel(true), "Win");
  assert.equal(wonLabel(false), "Loss");
  assert.equal(wonLabel(null), "—");
});

test("selects the first loaded run unless a valid selection exists", () => {
  const sessions = [{ runId: 9 }, { runId: 5 }];
  assert.equal(resolveSelectedRunId(sessions, null), 9);
  assert.equal(resolveSelectedRunId(sessions, 5), 5);
  assert.equal(resolveSelectedRunId(sessions, 42), 9);
  assert.equal(resolveSelectedRunId([], 5), null);
  assert.equal(runDetailForSelection(detail(), 7)?.runId, 7);
  assert.equal(runDetailForSelection(detail(), 8), null);
  assert.equal(runDetailForSelection(null, 7), null);
});

test("explains invalid, failed, reused, and unreviewed runs", () => {
  assert.deepEqual(llmRunNotices(null), []);
  assert.deepEqual(llmRunNotices(detail()), []);
  assert.match(llmRunNotices(detail({ status: "invalid" }))[0], /failed validation.*quant control/);
  assert.match(llmRunNotices(detail({ status: "error" }))[0], /call failed.*quant control/);
  assert.match(llmRunNotices(detail({ reusedFromRunId: 3 }))[0], /reused from run #3/);
  assert.match(llmRunNotices(detail({ reviewDate: null }))[0], /Awaiting review/);
});

test("formats call metadata, showing free calls as $0.00", () => {
  assert.equal(formatCost(0), "$0.00");
  assert.equal(formatCost(0.0015), "$0.0015");
  assert.equal(formatCost(1.234), "$1.23");
  assert.equal(formatCost(null), "—");
  assert.equal(formatTokens(900, 120), "900 in · 120 out");
  assert.equal(formatTokens(null, null), "—");
  assert.equal(formatLatency(2100), "2.1 s");
  assert.equal(formatLatency(null), "—");
  assert.equal(
    pilotOptionLabel(payload().pilots[0]),
    "test/model-a:free · rerank-v1 · configured",
  );
});

test("the shadow notice disclaims advice and keeps the quant basket operational", () => {
  assert.match(LLM_SHADOW_NOTICE, /Shadow evidence only/);
  assert.match(LLM_SHADOW_NOTICE, /operational picks are the quant basket/);
  assert.match(LLM_SHADOW_NOTICE, /not advice/);
  assert.doesNotMatch(LLM_SHADOW_NOTICE, /\b(buy|sell|target price|forecast)\b/i);
});

function evidence(overrides = {}) {
  return {
    startedSignalDate: "2026-11-18",
    sessions: 0,
    llmSessionWins: 0,
    quantCompoundedReturn: 0,
    llmCompoundedReturn: 0,
    compoundedEdge: 0,
    incompleteSessions: 1,
    unpairedSessions: 2,
    ...overrides,
  };
}

test("shows dashes instead of zero returns before any paired session", () => {
  const empty = pairedEvidenceDisplay(evidence());
  assert.equal(empty.sessions, "0");
  assert.equal(empty.llmSessionWins, "—");
  assert.deepEqual(empty.quantCompounded, { text: "—", tone: "neutral" });
  assert.deepEqual(empty.llmCompounded, { text: "—", tone: "neutral" });
  assert.deepEqual(empty.edge, { text: "—", tone: "neutral" });
  assert.equal(empty.incompleteSessions, "1");
  assert.equal(empty.unpairedSessions, "2");

  const paired = pairedEvidenceDisplay(evidence({
    sessions: 2,
    llmSessionWins: 1,
    quantCompoundedReturn: 0.012,
    llmCompoundedReturn: 0.004,
    compoundedEdge: -0.008,
  }));
  assert.equal(paired.llmSessionWins, "1 / 2");
  assert.deepEqual(paired.quantCompounded, { text: "+1.20%", tone: "positive" });
  assert.deepEqual(paired.edge, { text: "-0.80%", tone: "negative" });
  assert.equal(pairedEvidenceDisplay(null), null);
});

test("unreviewed pick returns read Pending, reviewed gaps read as a dash", () => {
  assert.equal(pickReturnLabel(null, null), "Pending");
  assert.equal(pickReturnLabel(null, "2026-11-19"), "—");
  assert.equal(pickReturnLabel(0.04, "2026-11-19"), "+4.00%");
});

test("labels superseded runs instead of awaiting review", () => {
  const notices = llmRunNotices(detail({ reviewDate: null, superseded: true }));
  assert.equal(notices.length, 1);
  assert.match(notices[0], /Superseded.*never be reviewed/);
  assert.match(LLM_PICK_CAPTION, /not a recommendation/);
});

test("detail-first breakpoint matches the stylesheet", () => {
  assert.equal(LLM_DETAIL_FIRST_QUERY, "(max-width: 1180px)");
  const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
  assert.match(css, /@media \(max-width: 1180px\) \{\s*\.llm-pilot-view \.review-history-layout/);
});
