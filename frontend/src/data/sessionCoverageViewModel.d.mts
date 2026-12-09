import type { CoverageBasket, CoverageBasketReason, CoverageSummary, SessionCoverage } from "../domain/sessionCoverage";

export interface CoverageSummaryItem {
  key: keyof CoverageSummary;
  label: string;
  value: number;
  attention: boolean;
}

export interface CoverageBasketRow extends CoverageBasket {
  reasonLabel: string;
  reasonDetail: string;
}

export function coverageReasonLabel(reason: CoverageBasketReason | string): string;
export function coverageReasonDetail(
  reason: CoverageBasketReason | string,
  newestSnapshotHasNoPicks?: boolean,
  signalDateAlreadyReviewed?: boolean,
): string;
export function coverageWindowLabel(coverage: SessionCoverage | null): string;
export function coverageSummaryItems(coverage: SessionCoverage | null): CoverageSummaryItem[];
export function coverageIsComplete(coverage: SessionCoverage | null): boolean;
export function coverageBasketRows(coverage: SessionCoverage | null): CoverageBasketRow[];
export function coverageMissingSessions(coverage: SessionCoverage | null): string[];
