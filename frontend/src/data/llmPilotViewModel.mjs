export const LLM_SHADOW_NOTICE =
  "Shadow evidence only — operational picks are the quant basket. Model text is stored evidence, not advice.";

export function llmPilotDisplayState(status, payload) {
  if (status === "error") return "error";
  if (!payload) return "loading";
  if (payload.selectedPilot == null || payload.pilots.length === 0) return "empty";
  return "ready";
}

const PAIR_STATUS_LABELS = {
  awaiting_review: "Awaiting review",
  complete: "Complete pair",
  incomplete: "Incomplete pair",
  unpaired: "Unpaired",
};

const PAIR_STATUS_TONES = {
  awaiting_review: "pending",
  complete: "complete",
  incomplete: "incomplete",
  unpaired: "unpaired",
};

export function pairStatusLabel(status) {
  return PAIR_STATUS_LABELS[status] ?? String(status ?? "unknown").replaceAll("_", " ");
}

export function pairStatusTone(status) {
  return PAIR_STATUS_TONES[status] ?? "pending";
}

const RUN_STATUS_LABELS = { ok: "Valid answer", invalid: "Invalid answer", error: "Call error" };
const RUN_STATUS_TONES = { ok: "complete", invalid: "incomplete", error: "failed" };

export function runStatusLabel(status) {
  return RUN_STATUS_LABELS[status] ?? String(status ?? "unknown");
}

export function runStatusTone(status) {
  return RUN_STATUS_TONES[status] ?? "pending";
}

export function signedPercent(value, digits = 2) {
  if (value == null || !Number.isFinite(value)) return "—";
  const scaled = value * 100;
  const rounded = Number(scaled.toFixed(digits));
  if (rounded === 0) return `${(0).toFixed(digits)}%`;
  return `${rounded > 0 ? "+" : ""}${scaled.toFixed(digits)}%`;
}

export function valueTone(value) {
  if (value == null || !Number.isFinite(value)) return "neutral";
  if (value > 0) return "positive";
  if (value < 0) return "negative";
  return "neutral";
}

export function armReturnLabel(arm) {
  if (!arm) return "No basket";
  if (arm.avgReturn == null) return "Pending";
  return signedPercent(arm.avgReturn);
}

export function resolveSelectedRunId(sessions, currentId) {
  if (currentId != null && sessions.some((session) => session.runId === currentId)) return currentId;
  return sessions[0]?.runId ?? null;
}

export function runDetailForSelection(detail, selectedId) {
  if (detail == null || selectedId == null || detail.runId !== selectedId) return null;
  return detail;
}

export function pilotOptionLabel(pilot) {
  return `${pilot.modelId} · ${pilot.promptVersion}${pilot.isConfigured ? " · configured" : ""}`;
}

export function formatCost(costUsd) {
  if (costUsd == null || !Number.isFinite(costUsd)) return "—";
  if (costUsd === 0) return "$0.00";
  return `$${costUsd < 0.01 ? costUsd.toFixed(4) : costUsd.toFixed(2)}`;
}

export function formatTokens(promptTokens, completionTokens) {
  if (promptTokens == null && completionTokens == null) return "—";
  return `${promptTokens ?? "—"} in · ${completionTokens ?? "—"} out`;
}

export function formatLatency(latencyMs) {
  if (latencyMs == null || !Number.isFinite(latencyMs)) return "—";
  return `${(latencyMs / 1000).toFixed(1)} s`;
}

export function wonLabel(won) {
  if (won == null) return "—";
  return won ? "Win" : "Loss";
}

export function llmRunNotices(detail) {
  if (!detail) return [];
  const notices = [];
  if (detail.status === "invalid") {
    notices.push("The model answer failed validation, so no LLM basket was published. Only the quant control is recorded for this session.");
  } else if (detail.status === "error") {
    notices.push("The model call failed, so no LLM basket was published. Only the quant control is recorded for this session.");
  }
  if (detail.reusedFromRunId != null) {
    notices.push(`Stored answer reused from run #${detail.reusedFromRunId}; no new model call was made for this snapshot.`);
  }
  if (detail.superseded) {
    notices.push("Superseded: a later snapshot or an existing review owns this signal date, so this run will never be reviewed and is not part of the pilot evidence.");
  } else if (detail.reviewDate == null) {
    notices.push("Awaiting review: returns appear after the target trade date is reviewed.");
  }
  return notices;
}

// The LLM Pilot view puts run detail before the history list at or below this
// width (styles.css uses the same 1180px breakpoint).
export const LLM_DETAIL_FIRST_QUERY = "(max-width: 1180px)";

export const LLM_PICK_CAPTION = "Stored model output, not a recommendation.";

export function pairedEvidenceDisplay(evidence) {
  if (!evidence) return null;
  const hasPairs = evidence.sessions > 0;
  const metric = (value) => ({
    text: hasPairs ? signedPercent(value) : "—",
    tone: hasPairs ? valueTone(value) : "neutral",
  });
  return {
    sessions: String(evidence.sessions),
    llmSessionWins: hasPairs ? `${evidence.llmSessionWins} / ${evidence.sessions}` : "—",
    quantCompounded: metric(evidence.quantCompoundedReturn),
    llmCompounded: metric(evidence.llmCompoundedReturn),
    edge: metric(evidence.compoundedEdge),
    incompleteSessions: String(evidence.incompleteSessions),
    unpairedSessions: String(evidence.unpairedSessions),
  };
}

export function pickReturnLabel(returnPct, reviewDate) {
  if (returnPct != null && Number.isFinite(returnPct)) return signedPercent(returnPct);
  return reviewDate == null ? "Pending" : "—";
}
