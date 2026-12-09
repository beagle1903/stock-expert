export type LlmRunStatus = "ok" | "invalid" | "error";
export type LlmPairStatus = "awaiting_review" | "complete" | "incomplete" | "unpaired";

export interface LlmPilotSummary {
  name: string;
  modelId: string;
  promptVersion: string;
  status: string;
  startedSignalDate: string;
  isConfigured: boolean;
}

export interface LlmPilotEvidence {
  startedSignalDate: string;
  sessions: number;
  llmSessionWins: number;
  quantCompoundedReturn: number;
  llmCompoundedReturn: number;
  compoundedEdge: number;
  incompleteSessions: number;
  unpairedSessions: number;
}

export interface LlmPilotArmSummary {
  pickCount: number;
  evaluatedCount: number;
  wins: number;
  avgReturn: number | null;
  isComplete: boolean;
}

export interface LlmPilotSession {
  runId: number;
  signalSnapshotId: number;
  signalDate: string;
  targetTradeDate: string;
  reviewDate: string | null;
  runStatus: LlmRunStatus;
  reusedFromRunId: number | null;
  pairStatus: LlmPairStatus;
  quant: LlmPilotArmSummary | null;
  llm: LlmPilotArmSummary | null;
}

export interface LlmPilotPayload {
  pilots: LlmPilotSummary[];
  selectedPilot: string | null;
  evidence: LlmPilotEvidence | null;
  sessions: LlmPilotSession[];
  sessionLimit: number;
  totalSessions: number;
}

export interface LlmRunPick {
  rank: number;
  ticker: string;
  rationale: string;
  candidateRank: number | null;
  quantScore: number | null;
  returnPct: number | null;
  won: boolean | null;
}

export interface LlmQuantControlPick {
  selectionRank: number;
  ticker: string;
  returnPct: number | null;
  won: boolean | null;
}

export interface LlmRunDetail {
  runId: number;
  pilotName: string;
  modelId: string;
  promptVersion: string;
  promptHash: string;
  status: LlmRunStatus;
  createdAt: string;
  signalSnapshotId: number;
  signalDate: string;
  targetTradeDate: string;
  reviewDate: string | null;
  promptTokens: number | null;
  completionTokens: number | null;
  costUsd: number | null;
  latencyMs: number | null;
  finishReason: string | null;
  attempts: number | null;
  reusedFromRunId: number | null;
  superseded: boolean;
  errorMessage: string | null;
  llmPicks: LlmRunPick[];
  quantControl: LlmQuantControlPick[];
  reasoningText: string | null;
  candidateTickers: string[];
}
