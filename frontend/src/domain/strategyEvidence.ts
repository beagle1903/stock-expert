import type { OpenCloseSummary } from "./openClose";

export type EvidenceWindow = "5" | "10" | "20" | "all";
export type EvidenceAvailability = "available" | "partial" | "unavailable";

export interface EvidenceMetricSummary {
  count: number;
  wins: number;
  averageReturn: number;
  winRate: number;
}

export interface StrategySummary {
  strategy: "score_ranked" | "bucketed";
  sessionCount: number;
  pickCount: number;
  evaluatedCount: number;
  wins: number;
  averageSessionReturn: number;
  compoundedReturn: number;
  pickWinRate: number;
}

export interface PilotSessionArm {
  pickCount: number;
  evaluatedCount: number;
  wins: number;
  averageReturn: number;
  isComplete: boolean;
  /** Secondary Yahoo open-to-close (#50); display only, never a pilot input. */
  openToClose?: OpenCloseSummary;
}

export interface PilotSessionEvidence {
  signalSnapshotId: number;
  signalDate: string;
  reviewDate: string;
  scoreRanked: PilotSessionArm | null;
  bucketed: PilotSessionArm | null;
  pairStatus: "complete" | "incomplete" | "unpaired";
}

export interface UniverseBenchmarkSession {
  reviewId: number;
  signalDate: string;
  reviewDate: string;
  strategyVersion: string;
  status: "captured" | "not_captured";
  picksReturn: number;
  universeMeanReturn: number | null;
  universeMedianReturn: number | null;
  universeSize: number | null;
  reviewSnapshotId: number | null;
  excessReturn: number | null;
}

export interface UniverseBenchmark {
  status: "captured" | "partial" | "not_captured";
  capturedSessionCount: number;
  notCapturedSessionCount: number;
  picksCompoundedReturn: number | null;
  universeCompoundedReturn: number | null;
  meanExcessReturn: number | null;
  sessionsBeatingUniverse: number;
  sessions: UniverseBenchmarkSession[];
}

export interface UniverseGuardrail {
  status: "not_applicable" | "insufficient_data" | "pass" | "flag";
  pilotStatus: string;
  sessionTarget: number;
  minimumMeanExcessReturn: number;
  sessionCount: number;
  meanExcessReturn: number | null;
  sessionsBeatingUniverse: number;
  startReviewDate: string | null;
  endReviewDate: string | null;
}

export interface StrategyEvidence {
  status: "available" | "empty";
  window: {
    requested: EvidenceWindow;
    availableReviewCount: number;
    includedReviewCount: number;
    startReviewDate: string | null;
    endReviewDate: string | null;
    sessionSpan: {
      startDate: string;
      endDate: string;
      sessionCount: number;
      missingSessionCount: number;
      missingSessions: string[];
    } | null;
  };
  pilot: {
    name: string;
    status: "not_started" | "active" | "promoted" | "rolled_back" | "failed";
    selectedStrategy: "score_ranked" | "bucketed";
    startedSignalDate?: string;
    completedSessions: number;
    bucketedSessionWins: number;
    scoreCompoundedReturn: number;
    bucketedCompoundedReturn: number;
    compoundedEdge: number;
    momentumWeight?: number;
    volumeWeight?: number;
    decisionReason: string;
    thresholds: {
      sessionTarget: number;
      minimumBucketedSessionWins: number;
      promotionEdge: number;
      rollbackEdge: number;
    };
  };
  comparison: {
    status: EvidenceAvailability;
    completePairedSessions: number;
    incompletePairedSessions: number;
    unpairedSessions: number;
    bucketedSessionWins: number;
    strategies: StrategySummary[];
    sessions: PilotSessionEvidence[];
  };
  universeBenchmark: UniverseBenchmark;
  universeGuardrail: UniverseGuardrail;
  candidateEvidence: {
    status: EvidenceAvailability;
    capturedReviewCount: number;
    missingReviewCount: number;
    sessionCount: number;
    candidateCount: number;
    rankBands: Array<{ band: string } & EvidenceMetricSummary>;
    cutoffAnalysis: {
      cutoffs: Array<{ cutoff: string } & EvidenceMetricSummary>;
      bestCutoff: string | null;
      minimumObservations: number;
    };
    patterns: Array<{ pattern: string } & EvidenceMetricSummary>;
    setupPenalty: {
      averagePenalty: number;
      penalized: EvidenceMetricSummary;
      unpenalized: EvidenceMetricSummary;
    };
    strategies: Array<{ strategy: string } & EvidenceMetricSummary>;
    note: string;
  };
  // Optional: payloads from before issue #43 have no factor section.
  factorEvidence?: FactorEvidence;
  breadth: {
    status: EvidenceAvailability;
    availableSessionCount: number;
    unavailableSessionCount: number;
    averageAdvancerRatio: number | null;
    minimumAdvancerRatio: number | null;
    maximumAdvancerRatio: number | null;
    sessions: Array<{
      reviewId: number;
      signalDate: string;
      reviewDate: string;
      signalSnapshotId: number | null;
      status: "available" | "unavailable";
      universeCount: number;
      advancerCount: number;
      advancerRatio: number | null;
    }>;
  };
}

// Issue #43: descriptive per-field evidence over review-owned candidate outcomes.
export interface FactorEvidenceField {
  field: "score" | "momentum" | "volume" | "technical" | "quality" | "fundamental" | "setup_penalty";
  icSessionCount: number;
  meanRankIc: number | null;
  tStat: number | null;
  positiveIcShare: number | null;
  topHitRate: number | null;
  topHitCount: number;
  rankBands: Array<{ band: string; count: number; avgReturn: number | null }>;
}

export interface FactorEvidence {
  status: "available" | "unavailable";
  sessionCount: number;
  skippedSessionCount: number;
  minimumCandidatesPerSession: number;
  candidateCount: number;
  hitRateTopN: number;
  baseWinRate: number | null;
  fields: FactorEvidenceField[];
  note: string;
}
