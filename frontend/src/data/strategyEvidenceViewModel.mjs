export const evidenceWindowOptions = ["5", "10", "20", "all"];

export function createLatestRequestGuard() {
  let latestRequestId = 0;
  return {
    begin() {
      latestRequestId += 1;
      return latestRequestId;
    },
    isLatest(requestId) {
      return requestId === latestRequestId;
    },
    invalidate() {
      latestRequestId += 1;
    },
  };
}

export function appContentMode(activeView, hasDashboardData) {
  if (activeView === "diagnostics") return "strategy_lab";
  if (activeView === "snapshots") return "snapshot_history";
  if (activeView === "llm") return "llm_pilot";
  return hasDashboardData ? "dashboard" : "dashboard_unavailable";
}

const MISSING_SESSION_LIST_LIMIT = 5;

function missingSessionNotice(span) {
  const count = span?.missingSessionCount ?? 0;
  if (count <= 0) return null;
  const listed = span.missingSessions.slice(0, MISSING_SESSION_LIST_LIMIT);
  const remainder = count - listed.length;
  const dates = remainder > 0 ? [...listed, `+${remainder} more`] : listed;
  const subject = count === 1 ? "1 BIST session" : `${count} BIST sessions`;
  const verb = count === 1 ? "has" : "have";
  return `Degraded evidence: ${subject} from signal date ${span.startDate} to review date ${span.endDate} `
    + `${verb} no operational (daily CSV or legacy) snapshot (${dates.join(", ")}).`;
}

export function windowSessionLabel(evidence) {
  const span = evidence?.window?.sessionSpan;
  if (!span) return null;
  const count = span.missingSessionCount;
  return `${count} missing session${count === 1 ? "" : "s"}`;
}

export function evidenceDisplayState(evidence) {
  if (!evidence || evidence.status === "empty") {
    return { kind: "empty", notices: [] };
  }
  const notices = [];
  const missingNotice = missingSessionNotice(evidence.window?.sessionSpan);
  if (missingNotice) notices.push(missingNotice);
  if (evidence.comparison.status === "partial") {
    notices.push("Incomplete or unpaired pilot sessions are excluded from the comparison.");
  } else if (evidence.comparison.status === "unavailable") {
    notices.push("No persisted paired pilot sessions are available in this review window.");
  }
  const benchmarkNotice = universeBenchmarkNotice(evidence.universeBenchmark);
  if (benchmarkNotice) notices.push(benchmarkNotice);
  if (evidence.candidateEvidence.status !== "available") {
    notices.push("Some reviews do not contain persisted candidate outcomes.");
  }
  if (evidence.factorEvidence && evidence.factorEvidence.status !== "available") {
    notices.push(
      `No review in this window has at least ${evidence.factorEvidence.minimumCandidatesPerSession} stored candidates, so factor evidence is unavailable.`,
    );
  }
  if (evidence.breadth.status !== "available") {
    notices.push("Some reviews do not identify a signal snapshot for breadth evidence.");
  }
  return { kind: notices.length ? "partial" : "complete", notices };
}

export function findStrategySummary(evidence, strategy) {
  return evidence?.comparison.strategies.find((row) => row.strategy === strategy) ?? null;
}

export function findEvidencePattern(evidence, pattern) {
  return evidence?.candidateEvidence.patterns.find((row) => row.pattern === pattern) ?? null;
}

// Issue #42: reviews stored before the universe benchmark existed are
// not_captured and are never recomputed from later data.
export function universeBenchmarkNotice(benchmark) {
  if (!benchmark || benchmark.status === "captured") return null;
  if (benchmark.status === "not_captured") {
    return "No review in this window has a stored universe benchmark. Reviews persisted before it existed are not captured and are never recomputed.";
  }
  const count = benchmark.notCapturedSessionCount;
  return `${count} review${count === 1 ? "" : "s"} in this window predate${count === 1 ? "s" : ""} the universe benchmark (not captured); `
    + `excess return covers the ${benchmark.capturedSessionCount} captured session${benchmark.capturedSessionCount === 1 ? "" : "s"} only.`;
}

function signedPercent(value) {
  return `${value > 0 ? "+" : ""}${(value * 100).toFixed(2)}%`;
}

export function guardrailDisplay(guardrail) {
  if (!guardrail) {
    return { tone: "pending", title: "Not available", detail: "No guardrail evidence was returned." };
  }
  const target = guardrail.sessionTarget;
  const threshold = signedPercent(guardrail.minimumMeanExcessReturn);
  const mean = guardrail.meanExcessReturn === null ? "—" : signedPercent(guardrail.meanExcessReturn);
  const suffix = "Flag only: it never switches strategy.";
  if (guardrail.status === "not_applicable") {
    return {
      tone: "pending",
      title: "Not applicable",
      detail: `The pilot is ${guardrail.pilotStatus.replaceAll("_", " ")} as of this window; the guardrail watches the promoted bucketed strategy only. ${suffix}`,
    };
  }
  if (guardrail.status === "insufficient_data") {
    return {
      tone: "pending",
      title: "Insufficient data",
      detail: `${guardrail.sessionCount} of ${target} captured bucketed sessions (mean excess ${mean}); no pass or fail until ${target} exist. ${suffix}`,
    };
  }
  const range = `review dates ${guardrail.startReviewDate} to ${guardrail.endReviewDate}`;
  if (guardrail.status === "flag") {
    return {
      tone: "flag",
      title: "Flagged",
      detail: `Latest ${target} sessions average ${mean} excess vs the equal-weight universe, below the ${threshold} threshold (${range}). ${suffix}`,
    };
  }
  return {
    tone: "pass",
    title: "Pass",
    detail: `Latest ${target} sessions average ${mean} excess vs the equal-weight universe, at or above the ${threshold} threshold (${range}). ${suffix}`,
  };
}

// "—" when no review in the window has a stored benchmark, so not_captured
// never reads as zero sessions beaten.
export function beatingUniverseLabel(benchmark) {
  if (!benchmark || benchmark.capturedSessionCount === 0) return "—";
  const base = `${benchmark.sessionsBeatingUniverse}/${benchmark.capturedSessionCount}`;
  return benchmark.notCapturedSessionCount > 0 ? `${base} captured` : base;
}

// Issue #43: factor evidence is descriptive only; these helpers never rank.
export function factorCoverageLabel(factor) {
  if (!factor) return "Factor evidence not reported";
  const sessions = `${factor.sessionCount} session${factor.sessionCount === 1 ? "" : "s"}`;
  const skipped = factor.skippedSessionCount > 0
    ? ` · ${factor.skippedSessionCount} skipped (under ${factor.minimumCandidatesPerSession} candidates)`
    : "";
  return `${sessions} with ${factor.minimumCandidatesPerSession}+ candidates · ${factor.candidateCount} candidates${skipped}`;
}

export const FACTOR_T_STAT_MARK = 2;

export function factorIcStrength(row) {
  if (row.tStat === null || row.tStat === undefined) return "undefined";
  return Math.abs(row.tStat) >= FACTOR_T_STAT_MARK ? "notable" : "noise";
}
