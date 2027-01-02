/**
 * Secondary open-to-close return from optional Yahoo OHLCV bars (issue #50).
 * The primary return runs previous close to close (fiyat.csv has no open), so it
 * includes the overnight gap. Display only: never used for ranking or decisions.
 */
export type OpenCloseStatus = "captured" | "not_captured";

export interface PickOpenClose {
  status: OpenCloseStatus;
  basis: "yahoo_open_to_close";
  source: string | null;
  sourceSnapshotId: number | null;
  openPrice: number | null;
  closePrice: number | null;
  returnPct: number | null;
  /** Primary return minus open-to-close return; null when not captured. */
  gapContribution: number | null;
}

export interface OpenCloseSummary {
  status: "captured" | "partial" | "not_captured";
  basis: "yahoo_open_to_close";
  source: string;
  capturedCount: number;
  pickCount: number;
  averageReturn: number | null;
  /** Primary average over the same captured picks. */
  primaryAverageReturn: number | null;
  gapContribution: number | null;
}
