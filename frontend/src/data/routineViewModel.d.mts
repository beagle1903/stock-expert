import type { RoutineMarketDate, RoutineMarketDateStatus } from "../domain/routine";

export interface MarketDateSummary {
  status: RoutineMarketDateStatus;
  /** ISO date when the Zaman column gave one; render with displayDate. */
  date: string | null;
  /** Text shown instead of a date when there is none. */
  label: string | null;
  detail: string;
  attention: boolean;
}

export function marketDateSummary(marketDate: RoutineMarketDate | null | undefined): MarketDateSummary;
