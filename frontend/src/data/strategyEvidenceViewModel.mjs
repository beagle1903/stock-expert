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
  if (evidence.candidateEvidence.status !== "available") {
    notices.push("Some reviews do not contain persisted candidate outcomes.");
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
