import type { ReviewSummary, SignalWindow } from "./dashboard";
import type { OpenCloseSummary, PickOpenClose } from "./openClose";

export type PlaybackAvailability = "available" | "partial" | "unavailable";

export interface StrategyPlaybackPick {
  basketOrder: number;
  ticker: string;
  score: number;
  candidateRank: number | null;
  selectionBucket: string | null;
  signals: {
    momentum: number;
    volume: number;
    technical: number;
    fundamental: number;
    quality: number;
    setupPenalty: number;
  } | null;
  outcome: {
    openPrice: number;
    closePrice: number;
    returnPct: number;
    won: boolean;
  };
  openToClose?: PickOpenClose;
}

export interface StrategyPlayback {
  review: ReviewSummary;
  signal: {
    status: "available" | "unavailable";
    snapshotId: number | null;
    signalDate: string;
    targetTradeDate: string;
    importedAt: string | null;
    source: string | null;
    universeCount: number;
    advancerCount: number;
    advancerRatio: number | null;
    signalWindow?: SignalWindow;
  };
  strategy: {
    version: string;
    selectedStrategy: "score_ranked" | "bucketed";
    weightsStatus: "available" | "unavailable";
    momentumWeight: number | null;
    volumeWeight: number | null;
    weightDate: string | null;
  };
  basket: {
    status: "available" | "unavailable";
    attributionStatus: PlaybackAvailability;
    picks: StrategyPlaybackPick[];
  };
  pilotComparison: {
    status: PlaybackAvailability;
    arms: Array<{
      strategy: "score_ranked" | "bucketed";
      pickCount: number;
      evaluatedCount: number;
      wins: number;
      averageReturn: number;
      isComplete: boolean;
      openToClose?: OpenCloseSummary;
    }>;
  };
}
