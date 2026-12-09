export type CoverageBasketReason = "unreviewed" | "pending" | "superseded" | "non_session";

export interface CoverageSummary {
  missingSessions: number;
  unreviewedBaskets: number;
  pendingBaskets: number;
  supersededBaskets: number;
  nonSessionBaskets: number;
  nonSessionSnapshots: number;
}

export interface CoverageBasket {
  snapshotId: number;
  signalDate: string;
  targetTradeDate: string;
  reason: CoverageBasketReason;
  newestSnapshotHasNoPicks: boolean;
  signalDateAlreadyReviewed: boolean;
}

export interface NonSessionSnapshot {
  snapshotId: number;
  snapshotDate: string;
}

export interface SessionCoverage {
  asOf: string;
  start: string | null;
  summary: CoverageSummary;
  missingSessions: string[];
  unreviewedBaskets: CoverageBasket[];
  nonSessionSnapshots: NonSessionSnapshot[];
  calendarWarnings: string[];
}
